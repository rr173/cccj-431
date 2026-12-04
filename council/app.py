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
from . import payments as pay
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

            # ---------- 合同付款与对账 ----------
            if method == "GET" and path == "/funding/coverage":
                return self._send(200, coverage_payload(conn))

            if method == "POST" and path == "/accounts":
                with dbmod.transaction(conn):
                    return self._send(201, register_account(conn, self._body()))

            if method == "GET" and path == "/accounts":
                totals = account_totals(conn)
                return self._send(200, {"accounts": [account_dict(t) for t in totals.values()]})

            if len(parts) == 2 and parts[0] == "accounts":
                aid = parts[1]
                if method == "GET":
                    get_account_row(conn, aid)
                    return self._send(200, account_dict(account_totals(conn)[aid]))

            if len(parts) == 3 and parts[0] == "accounts" and parts[2] == "quota":
                aid = parts[1]
                if method == "PUT":
                    with dbmod.transaction(conn):
                        return self._send(200, adjust_quota(conn, aid, self._body()))

            if method == "POST" and path == "/contracts":
                with dbmod.transaction(conn):
                    return self._send(201, register_contract(conn, self._body()))

            if method == "GET" and path == "/contracts":
                rows = conn.execute(
                    "SELECT * FROM contracts ORDER BY created_at, id"
                ).fetchall()
                return self._send(200, {"contracts": [contract_summary_dict(conn, c) for c in rows]})

            if len(parts) == 2 and parts[0] == "contracts":
                cid = parts[1]
                if method == "GET":
                    c = get_contract_row(conn, cid)
                    return self._send(200, contract_dict(conn, c))

            if len(parts) == 3 and parts[0] == "contracts":
                cid, action = parts[1], parts[2]
                if method == "POST" and action == "close":
                    with dbmod.transaction(conn):
                        payload, changed = close_contract(conn, cid)
                        payload["close_action"] = "closed" if changed else "already_closed"
                        return self._send(200, payload)

                if method == "POST" and action == "requests":
                    with dbmod.transaction(conn):
                        payload, created = create_payment_request(conn, cid, self._body())
                        return self._send(201 if created else 200, payload)

                if method == "GET" and action == "instructions":
                    get_contract_row(conn, cid)
                    rows = conn.execute(
                        "SELECT * FROM payment_instructions WHERE contract_id=? ORDER BY created_at, id",
                        (cid,),
                    ).fetchall()
                    return self._send(200, {
                        "contract_id": cid,
                        "instructions": [instruction_dict(conn, ins) for ins in rows],
                    })

            if len(parts) == 4 and parts[0] == "contracts" and parts[2] == "instructions":
                cid, request_no = parts[1], parts[3]
                if method == "GET":
                    get_contract_row(conn, cid)
                    ins = conn.execute(
                        "SELECT * FROM payment_instructions WHERE contract_id=? AND request_no=?",
                        (cid, request_no),
                    ).fetchone()
                    if ins is None:
                        raise DomainError(
                            f"合同 {cid} 下没有请求编号 {request_no} 的指令", 404
                        )
                    return self._send(200, instruction_dict(conn, ins))

            if len(parts) == 2 and parts[0] == "payment-details":
                did = parts[1]
                if method == "GET":
                    d = conn.execute(
                        """
                        SELECT d.*, a.name AS account_name, c.payee AS payee
                        FROM payment_details d
                        JOIN fund_accounts a ON a.id=d.account_id
                        JOIN contracts c ON c.id=d.contract_id
                        WHERE d.id=?
                        """,
                        (did,),
                    ).fetchone()
                    if d is None:
                        raise DomainError(f"付款明细编号 {did} 不存在", 404)
                    return self._send(200, detail_dict(d))

            if len(parts) == 3 and parts[0] == "payment-details" and parts[2] == "reports":
                did = parts[1]
                if method == "POST":
                    with dbmod.transaction(conn):
                        return self._send(200, report_detail(conn, did, self._body()))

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

    # ==================== 合同付款与对账 ====================
    # 所有金额均为整数分；已付/待确认/失败全部由 payment_details 状态实时汇总。

    def get_account_row(conn, account_id: str):
        row = conn.execute(
            "SELECT * FROM fund_accounts WHERE id=?", (account_id,)
        ).fetchone()
        if row is None:
            raise DomainError(f"资金账户 {account_id} 不存在", 404)
        return row

    def account_totals(conn) -> dict[str, dict]:
        """每个账户的总额度、已付（success）、待确认（pending）与余下额度。"""
        rows = conn.execute(
            """
            SELECT a.id AS id, a.name AS name, a.quota AS quota, a.created_at AS created_at,
                   COALESCE(SUM(CASE WHEN d.status='success' THEN d.amount END), 0) AS paid,
                   COALESCE(SUM(CASE WHEN d.status='pending' THEN d.amount END), 0) AS pending
            FROM fund_accounts a
            LEFT JOIN payment_details d ON d.account_id = a.id
            GROUP BY a.id
            ORDER BY a.created_at, a.id
            """
        ).fetchall()
        out: dict[str, dict] = {}
        for r in rows:
            paid, pending = int(r["paid"]), int(r["pending"])
            out[r["id"]] = {
                "account_id": r["id"],
                "name": r["name"],
                "quota": int(r["quota"]),
                "paid": paid,
                "pending_confirmation": pending,
                "available": int(r["quota"]) - paid - pending,
                "created_at": r["created_at"],
            }
        return out

    def account_dict(t: dict) -> dict:
        return {
            "account_id": t["account_id"],
            "name": t["name"],
            "amount_unit": "cent",
            "quota": t["quota"],
            "paid": t["paid"],
            "pending_confirmation": t["pending_confirmation"],
            "available": t["available"],
            "created_at": t["created_at"],
        }

    def contract_financials(conn, contract_id: str) -> dict[str, int]:
        row = conn.execute(
            """
            SELECT
              COALESCE(SUM(CASE WHEN status='success' THEN amount END),0) AS paid,
              COALESCE(SUM(CASE WHEN status='pending' THEN amount END),0) AS pending,
              COALESCE(SUM(CASE WHEN status='failed' THEN amount END),0) AS failed
            FROM payment_details WHERE contract_id=?
            """,
            (contract_id,),
        ).fetchone()
        return {
            "paid": int(row["paid"]),
            "pending": int(row["pending"]),
            "failed": int(row["failed"]),
        }

    def get_contract_row(conn, contract_id: str):
        row = conn.execute(
            "SELECT * FROM contracts WHERE id=?", (contract_id,)
        ).fetchone()
        if row is None:
            raise DomainError(f"执行合同 {contract_id} 不存在", 404)
        return row

    def allowed_account_ids(conn, contract_id: str) -> list[str]:
        return [
            r["account_id"]
            for r in conn.execute(
                "SELECT account_id FROM contract_accounts WHERE contract_id=? ORDER BY account_id",
                (contract_id,),
            ).fetchall()
        ]

    def open_demands(conn, *, skip_contract_id: str | None = None) -> list[dict]:
        """所有未结项合同的未请款金额 U=C-已付-待确认（失败明细已恢复）。"""
        demands = []
        rows = conn.execute(
            "SELECT * FROM contracts WHERE status='open' ORDER BY created_at, id"
        ).fetchall()
        for c in rows:
            if skip_contract_id and c["id"] == skip_contract_id:
                continue
            fin = contract_financials(conn, c["id"])
            u = int(c["commitment"]) - fin["paid"] - fin["pending"]
            demands.append(
                {
                    "contract_id": c["id"],
                    "amount": max(0, u),
                    "allowed": allowed_account_ids(conn, c["id"]),
                }
            )
        return demands

    def coverage_payload(conn) -> dict:
        totals = account_totals(conn)
        headroom = {aid: t["available"] for aid, t in totals.items()}
        demands = open_demands(conn)
        solved = pay.coverage_solve(headroom, demands)
        return {
            "feasible": solved["feasible"],
            "amount_unit": "cent",
            "total_headroom": sum(headroom.values()),
            "total_unrequested": solved["need"],
            "shortfall": solved["shortfall"],
            "accounts": [account_dict(t) for t in totals.values()],
            "contracts": [
                {
                    "contract_id": d["contract_id"],
                    "remaining_requestable": d["amount"],
                    "allowed_account_ids": d["allowed"],
                }
                for d in demands
            ],
            "planned_allocations": [
                {"contract_id": cid, "account_id": aid, "amount": amt}
                for (cid, aid), amt in sorted(solved["assignment"].items())
            ],
        }

    def assert_coverage(
        conn,
        *,
        headroom: dict[str, int] | None = None,
        demands: list[dict] | None = None,
        context: str = "当前",
    ) -> None:
        if headroom is None:
            headroom = {
                aid: t["available"] for aid, t in account_totals(conn).items()
            }
        if demands is None:
            demands = open_demands(conn)
        solved = pay.coverage_solve(headroom, demands)
        if not solved["feasible"]:
            raise DomainError(
                f"资金覆盖不足（{context}）：未结项合同未请款金额合计 "
                f"{solved['need']} 分，在可用账户间调配后最多覆盖 {solved['flow']} 分，"
                f"缺口 {solved['shortfall']} 分；请先登记/上调账户额度或调整合同",
                409,
            )

    def register_account(conn, body: dict) -> dict:
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            raise DomainError("账户 name 必填", 400)
        quota = pay.strict_cents(body.get("quota"), "quota（总额度）")
        account_id = body.get("account_id")
        if account_id is None or account_id == "":
            account_id = new_id("acct")
        else:
            account_id = pay.validate_account_id(account_id)
            exists = conn.execute(
                "SELECT 1 FROM fund_accounts WHERE id=?", (account_id,)
            ).fetchone()
            if exists is not None:
                raise DomainError(f"资金账户 {account_id} 已存在", 409)
        conn.execute(
            "INSERT INTO fund_accounts(id, name, quota, created_at) VALUES (?,?,?,?)",
            (account_id, name.strip(), quota, now_iso()),
        )
        record_event(
            conn,
            "fund_account_registered",
            {"account_id": account_id, "name": name.strip(), "quota": quota},
        )
        return account_dict(account_totals(conn)[account_id])

    def adjust_quota(conn, account_id: str, body: dict) -> dict:
        acct = get_account_row(conn, account_id)
        new_quota = pay.strict_cents(body.get("quota"), "quota（新总额度）")
        totals = account_totals(conn)
        cur = totals[account_id]
        used = cur["paid"] + cur["pending_confirmation"]
        if new_quota < used:
            raise DomainError(
                f"新额度 {new_quota} 分低于该账户已付+待确认 {used} 分，"
                "会造成透支，拒绝下调",
                409,
            )
        # 假设改额后的剩余额度，重新做全局覆盖判定
        headroom = {aid: t["available"] for aid, t in totals.items()}
        headroom[account_id] = new_quota - used
        assert_coverage(
            conn,
            headroom=headroom,
            demands=open_demands(conn),
            context="调整额度后",
        )
        old_quota = int(acct["quota"])
        conn.execute(
            "UPDATE fund_accounts SET quota=? WHERE id=?", (new_quota, account_id)
        )
        record_event(
            conn,
            "account_quota_adjusted",
            {
                "account_id": account_id,
                "old_quota": old_quota,
                "new_quota": new_quota,
                "paid": cur["paid"],
                "pending": cur["pending_confirmation"],
            },
        )
        return account_dict(account_totals(conn)[account_id])

    def register_contract(conn, body: dict) -> dict:
        case_id = body.get("case_id")
        clause_id = body.get("clause_id")
        payee = body.get("payee")
        if not case_id or not clause_id:
            raise DomainError("case_id 与 clause_id 必填", 400)
        if not isinstance(payee, str) or not payee.strip():
            raise DomainError("payee（收款方）必填", 400)
        payee = payee.strip()
        if len(payee) > 120:
            raise DomainError("payee 过长（≤120 字符）", 400)
        commitment = pay.strict_cents(body.get("commitment"), "commitment（承诺金额）", positive=True)
        raw_accounts = body.get("account_ids")
        if not isinstance(raw_accounts, list) or not raw_accounts:
            raise DomainError("account_ids 必须是非空数组（合同可用账户）", 400)
        account_ids: list[str] = []
        for aid in raw_accounts:
            if not isinstance(aid, str) or not aid:
                raise DomainError("account_ids 每项必须是账户 ID 字符串", 400)
            aid = pay.validate_account_id(aid)
            if aid in account_ids:
                raise DomainError(f"可用账户重复: {aid}", 400)
            account_ids.append(aid)

        case = get_case(conn, case_id)
        if case["status"] != "opened":
            raise DomainError(
                f"子案 {case_id} 状态为 {case['status']}，只有已开票公布的子案条款可登记执行合同",
                409,
            )
        opening = conn.execute(
            "SELECT passed FROM openings WHERE case_id=?", (case_id,)
        ).fetchone()
        if opening is None:
            raise DomainError(f"子案 {case_id} 尚未开票公布", 409)
        if not opening["passed"]:
            raise DomainError(
                f"子案 {case_id} 开票结果为未通过（passed=false），不能为其条款登记执行合同",
                409,
            )
        in_case = conn.execute(
            "SELECT 1 FROM case_clauses WHERE case_id=? AND clause_id=?",
            (case_id, clause_id),
        ).fetchone()
        if in_case is None:
            raise DomainError(
                f"条款 {clause_id} 不属于已公布子案 {case_id}", 422
            )

        # 主体资格通过后再核对账户存在性
        for aid in account_ids:
            get_account_row(conn, aid)  # 不存在 -> 404

        contract_id = new_id("ct")
        # 新合同以全额未请款需求加入全局覆盖判定
        totals = account_totals(conn)
        headroom = {aid: t["available"] for aid, t in totals.items()}
        demands = open_demands(conn)
        demands.append(
            {
                "contract_id": contract_id,
                "amount": commitment,
                "allowed": account_ids,
            }
        )
        assert_coverage(
            conn,
            headroom=headroom,
            demands=demands,
            context="接受新合同后",
        )

        conn.execute(
            """
            INSERT INTO contracts(id, case_id, clause_id, payee, commitment,
                                  status, released_unrequested, created_at)
            VALUES (?,?,?,?,?, 'open', 0, ?)
            """,
            (contract_id, case_id, clause_id, payee, commitment, now_iso()),
        )
        conn.executemany(
            "INSERT INTO contract_accounts(contract_id, account_id) VALUES (?,?)",
            [(contract_id, aid) for aid in account_ids],
        )
        record_event(
            conn,
            "contract_registered",
            {
                "contract_id": contract_id,
                "case_id": case_id,
                "clause_id": clause_id,
                "payee": payee,
                "commitment": commitment,
                "account_ids": account_ids,
            },
        )
        return contract_dict(conn, get_contract_row(conn, contract_id))

    def _parse_allocations(
        conn, body: dict, allowed: set[str], amount: int
    ) -> list[tuple[str, int]]:
        raw = body.get("allocations", body.get("details"))
        if raw is None:
            return []  # 调用方未指定 -> 服务端自动分摊
        if not isinstance(raw, list) or not raw:
            raise DomainError("allocations 必须是非空数组，或省略以由服务端分摊", 400)
        allocation: list[tuple[str, int]] = []
        seen: set[str] = set()
        total = 0
        for item in raw:
            if not isinstance(item, dict):
                raise DomainError("allocations 每项必须是 {account_id, amount} 对象", 400)
            aid = item.get("account_id")
            if not isinstance(aid, str) or not aid:
                raise DomainError("分摊明细缺少 account_id", 400)
            aid = pay.validate_account_id(aid)
            if aid not in allowed:
                raise DomainError(
                    f"账户 {aid} 不在该合同登记的可用账户 {sorted(allowed)} 内", 422
                )
            if aid in seen:
                raise DomainError(f"同一指令中账户 {aid} 出现多条明细，请合并", 400)
            seen.add(aid)
            amt = pay.strict_cents(item.get("amount"), f"分摊金额({aid})", positive=True)
            allocation.append((aid, amt))
            total += amt
        if total != amount:
            raise DomainError(
                f"分摊金额合计 {total} 分与请款金额 {amount} 分不一致", 400
            )
        return allocation

    def create_payment_request(conn, contract_id: str, body: dict):
        """发起请款。返回 (指令字典, 是否新建)；同号同额幂等取回原指令。"""
        contract = get_contract_row(conn, contract_id)
        request_no = pay.validate_request_no(body.get("request_no"))
        amount = pay.strict_cents(body.get("amount"), "amount（请款金额）", positive=True)

        existing = conn.execute(
            "SELECT * FROM payment_instructions WHERE contract_id=? AND request_no=?",
            (contract_id, request_no),
        ).fetchone()
        if existing is not None:
            if int(existing["amount"]) != amount:
                raise DomainError(
                    f"请求编号 {request_no} 已以 {existing['amount']} 分发起；"
                    "合同内同号只能重送同额请款，同号不同金额拒绝",
                    409,
                )
            # 幂等重送：无论合同是否已结项，都取回原指令（明细状态为最新）
            return instruction_dict(conn, existing), False

        if contract["status"] == "closed":
            raise DomainError(
                "合同已结项，停止新请款；使用原 request_no 重送可取回原指令", 409
            )

        fin = contract_financials(conn, contract_id)
        remaining = int(contract["commitment"]) - fin["paid"] - fin["pending"]
        if amount > remaining:
            raise DomainError(
                f"请款金额 {amount} 分超过合同剩余可请款金额 {remaining} 分"
                f"（承诺 {contract['commitment']} - 已付 {fin['paid']} - 待确认 {fin['pending']}）",
                422,
            )

        allowed = set(allowed_account_ids(conn, contract_id))
        allocation = _parse_allocations(conn, body, allowed, amount)
        client_specified = bool(allocation)

        totals = account_totals(conn)
        if not allocation:
            # 服务端按当前可行覆盖方案自动挑选分摊
            headroom0 = {aid: t["available"] for aid, t in totals.items()}
            demands0 = open_demands(conn)
            allocation = pay.auto_allocation(headroom0, demands0, contract_id, amount)

        # 逐账户透支校验（分摊固定后立即计入待确认）
        for aid, amt in allocation:
            if aid not in totals:
                raise DomainError(f"资金账户 {aid} 不存在", 404)
            if amt > totals[aid]["available"]:
                raise DomainError(
                    f"账户 {aid} 余下额度 {totals[aid]['available']} 分，"
                    f"无法承担明细 {amt} 分（扣除已付/待确认后不得透支）",
                    409,
                )

        # 发出后：新明细固定占用对应账户 H，本合同未请款额下降 amount；
        # 必须保证所有未结项合同的剩余承诺仍可同时覆盖。
        headroom_new = {aid: t["available"] for aid, t in totals.items()}
        for aid, amt in allocation:
            headroom_new[aid] -= amt
        demands_new = open_demands(conn, skip_contract_id=contract_id)
        demands_new.append(
            {
                "contract_id": contract_id,
                "amount": remaining - amount,
                "allowed": sorted(allowed),
            }
        )
        assert_coverage(
            conn,
            headroom=headroom_new,
            demands=demands_new,
            context="发出该请款分摊后",
        )

        instruction_id = new_id("ins")
        conn.execute(
            """
            INSERT INTO payment_instructions(id, contract_id, request_no, amount, created_at)
            VALUES (?,?,?,?,?)
            """,
            (instruction_id, contract_id, request_no, amount, now_iso()),
        )
        for line_no, (aid, amt) in enumerate(allocation, start=1):
            detail_id = new_id("payd")
            conn.execute(
                """
                INSERT INTO payment_details(id, instruction_id, contract_id, line_no,
                                            account_id, amount, status, created_at)
                VALUES (?,?,?,?,?,?, 'pending', ?)
                """,
                (
                    detail_id, instruction_id, contract_id, line_no,
                    aid, amt, now_iso(),
                ),
            )
        record_event(
            conn,
            "payment_request_created",
            {
                "instruction_id": instruction_id,
                "contract_id": contract_id,
                "request_no": request_no,
                "amount": amount,
                "allocations": [
                    {"account_id": aid, "amount": amt} for aid, amt in allocation
                ],
                "auto_allocated": not client_specified,
            },
        )
        ins_row = conn.execute(
            "SELECT * FROM payment_instructions WHERE id=?", (instruction_id,)
        ).fetchone()
        return instruction_dict(conn, ins_row), True

    def report_detail(conn, detail_id: str, body: dict) -> dict:
        result = body.get("result", body.get("status"))
        if result not in pay.REPORT_RESULTS:
            raise DomainError("result 必须是 success 或 failed", 400)
        detail = conn.execute(
            "SELECT * FROM payment_details WHERE id=?", (detail_id,)
        ).fetchone()
        if detail is None:
            raise DomainError(f"付款明细编号 {detail_id} 不存在", 404)

        replayed = False
        note = ""
        if detail["status"] != "pending":
            if detail["status"] == result:
                # 相同结果重送：终态只确认一次，不再记账
                replayed = True
            else:
                raise DomainError(
                    f"明细 {detail_id} 终态已是 {detail['status']}，"
                    f"冲突回报 {result} 拒绝（同一明细终态只能确认一次）",
                    409,
                )
        else:
            conn.execute(
                "UPDATE payment_details SET status=?, reported_at=? WHERE id=?",
                (result, now_iso(), detail_id),
            )
            contract = get_contract_row(conn, detail["contract_id"])
            if result == "failed":
                if contract["status"] == "open":
                    restore_to = "contract_requestable"
                    note = "失败明细金额已恢复为合同可请款金额，可凭新请求编号再次请款"
                else:
                    restore_to = "account_available"
                    note = "合同已结项，失败明细金额直接释放回资金账户可用额度"
            else:
                restore_to = None
                note = "成功明细计入账户已付；已付款不随结项退回"
            record_event(
                conn,
                "payment_detail_reported",
                {
                    "detail_id": detail_id,
                    "instruction_id": detail["instruction_id"],
                    "contract_id": detail["contract_id"],
                    "account_id": detail["account_id"],
                    "amount": int(detail["amount"]),
                    "result": result,
                    "contract_status": contract["status"],
                    "restored_to": restore_to,
                },
            )
        updated = conn.execute(
            """
            SELECT d.*, a.name AS account_name, c.payee AS payee, c.status AS contract_status
            FROM payment_details d
            JOIN fund_accounts a ON a.id = d.account_id
            JOIN contracts c ON c.id = d.contract_id
            WHERE d.id=?
            """,
            (detail_id,),
        ).fetchone()
        totals = account_totals(conn)[updated["account_id"]]
        fin = contract_financials(conn, updated["contract_id"])
        contract = get_contract_row(conn, updated["contract_id"])
        remaining = (
            int(contract["commitment"]) - fin["paid"] - fin["pending"]
            if contract["status"] == "open"
            else 0
        )
        return {
            "detail_id": updated["id"],
            "detail_no": updated["id"],
            "instruction_id": updated["instruction_id"],
            "contract_id": updated["contract_id"],
            "payee": updated["payee"],
            "account_id": updated["account_id"],
            "account_name": updated["account_name"],
            "amount": int(updated["amount"]),
            "status": updated["status"],
            "reported_at": updated["reported_at"],
            "idempotent_replay": replayed,
            "account_totals": account_dict(totals),
            "contract_amounts": {
                "commitment": int(contract["commitment"]),
                "paid": fin["paid"],
                "pending_confirmation": fin["pending"],
                "failed": fin["failed"],
                "remaining_requestable": remaining,
                "contract_status": contract["status"],
            },
            "note": note if not replayed else "相同终态重复回报，未重复记账",
        }

    def close_contract(conn, contract_id: str) -> tuple[dict, bool]:
        contract = get_contract_row(conn, contract_id)
        if contract["status"] == "closed":
            return contract_dict(conn, contract), False
        fin = contract_financials(conn, contract_id)
        # 结项释放的是"未请款承诺"：承诺 - 已付 - 待确认（失败明细已恢复）
        released = int(contract["commitment"]) - fin["paid"] - fin["pending"]
        if released < 0:  # 不变量被破坏才会发生；事务回滚
            raise DomainError("合同资金台账异常：在途/已付超过承诺金额", 500)
        conn.execute(
            "UPDATE contracts SET status='closed', closed_at=?, released_unrequested=? "
            "WHERE id=?",
            (now_iso(), released, contract_id),
        )
        record_event(
            conn,
            "contract_closed",
            {
                "contract_id": contract_id,
                "released_unrequested": released,
                "paid": fin["paid"],
                "pending": fin["pending"],
                "failed": fin["failed"],
            },
        )
        updated = get_contract_row(conn, contract_id)
        return contract_dict(conn, updated), True

    # ---------- 付款序列化 ----------

    def detail_dict(row) -> dict:
        keys = row.keys()
        return {
            "detail_id": row["id"],
            "detail_no": row["id"],
            "line_no": row["line_no"],
            "account_id": row["account_id"],
            "account_name": row["account_name"] if "account_name" in keys else None,
            "payee": row["payee"] if "payee" in keys else None,
            "amount": int(row["amount"]),
            "amount_unit": "cent",
            "status": row["status"],
            "reported_at": row["reported_at"],
        }

    def instruction_dict(conn, ins_row) -> dict:
        contract = get_contract_row(conn, ins_row["contract_id"])
        details = conn.execute(
            """
            SELECT d.*, a.name AS account_name, c.payee AS payee
            FROM payment_details d
            JOIN fund_accounts a ON a.id=d.account_id
            JOIN contracts c ON c.id=d.contract_id
            WHERE d.instruction_id=? ORDER BY d.line_no
            """,
            (ins_row["id"],),
        ).fetchall()
        dlist = [detail_dict(d) for d in details]
        sums = {"pending": 0, "success": 0, "failed": 0}
        for d in details:
            sums[d["status"]] += int(d["amount"])
        if all(d["status"] == "pending" for d in details):
            overall = "issued"
        elif all(d["status"] != "pending" for d in details):
            overall = "completed_success" if all(d["status"] == "success" for d in details) \
                else "completed_with_failures"
        else:
            overall = "partially_reported"
        return {
            "instruction_id": ins_row["id"],
            "instruction_no": ins_row["id"],
            "contract_id": ins_row["contract_id"],
            "request_no": ins_row["request_no"],
            "payee": contract["payee"],
            "amount": int(ins_row["amount"]),
            "amount_unit": "cent",
            "status": overall,
            "created_at": ins_row["created_at"],
            "details": dlist,
            "totals": {
                "pending_confirmation": sums["pending"],
                "paid": sums["success"],
                "failed": sums["failed"],
            },
        }

    def contract_summary_dict(conn, c) -> dict:
        fin = contract_financials(conn, c["id"])
        remaining = (
            int(c["commitment"]) - fin["paid"] - fin["pending"]
            if c["status"] == "open"
            else 0
        )
        return {
            "contract_id": c["id"],
            "case_id": c["case_id"],
            "clause_id": c["clause_id"],
            "payee": c["payee"],
            "amount_unit": "cent",
            "commitment": int(c["commitment"]),
            "status": c["status"],
            "created_at": c["created_at"],
            "closed_at": c["closed_at"],
            "allowed_account_ids": allowed_account_ids(conn, c["id"]),
            "amounts": {
                "commitment": int(c["commitment"]),
                "paid": fin["paid"],
                "pending_confirmation": fin["pending"],
                "failed": fin["failed"],
                "remaining_requestable": remaining,
                "released_unrequested": int(c["released_unrequested"]),
            },
        }

    def contract_dict(conn, c) -> dict:
        base = contract_summary_dict(conn, c)
        totals = account_totals(conn)
        base["allowed_accounts"] = [
            account_dict(totals[aid])
            for aid in allowed_account_ids(conn, c["id"])
            if aid in totals
        ]
        instructions = conn.execute(
            "SELECT * FROM payment_instructions WHERE contract_id=? ORDER BY created_at, id",
            (c["id"],),
        ).fetchall()
        base["instructions"] = [instruction_dict(conn, ins) for ins in instructions]
        return base

    return ThreadingHTTPServer, Handler, conn
