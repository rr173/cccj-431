"""领域规则：听证结论、轮次判断、发布条件。

核心不变量：
- 条款有稳定编号，同一时刻只归属于一个议案或子案；
- 逐条意见（per_clause）在其涉及的任一子案中分别可用；
- 连带意见（bundled）只有全部条款仍同案时才有效，拆开即"待重述"，
  不得算作任何子案的支持；重述逐条优先且只覆盖明确声明的条款；
- 听证结论带轮次号，与票箱快照在同一事务内核对。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

POSITION_RANK = {"oppose": 3, "abandon": 2, "support": 1}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class DomainError(Exception):
    def __init__(
        self,
        message: str,
        status: int = 400,
        details: Any = None,
    ):
        super().__init__(message)
        self.status = status
        self.details = details


# ---------- 基础查询 ----------

def get_proposal(conn: sqlite3.Connection, proposal_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM proposals WHERE id=?", (proposal_id,)
    ).fetchone()
    if row is None:
        raise DomainError(f"议案 {proposal_id} 不存在", 404)
    return row


def get_case(conn: sqlite3.Connection, case_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM vote_cases WHERE id=?", (case_id,)
    ).fetchone()
    if row is None:
        raise DomainError(f"子案 {case_id} 不存在", 404)
    return row


def require_active_case(conn: sqlite3.Connection, case_id: str) -> sqlite3.Row:
    case = get_case(conn, case_id)
    if case["status"] != "active":
        raise DomainError(
            f"子案 {case_id} 当前状态为 {case['status']}，不允许该操作", 409
        )
    return case


def case_clauses(conn: sqlite3.Connection, case_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT c.* FROM case_clauses cc
        JOIN clauses c ON c.id = cc.clause_id
        WHERE cc.case_id=?
        ORDER BY c.proposal_id, c.code
        """,
        (case_id,),
    ).fetchall()


def case_clause_ids(conn: sqlite3.Connection, case_id: str) -> set[str]:
    return {
        r["clause_id"]
        for r in conn.execute(
            "SELECT clause_id FROM case_clauses WHERE case_id=?", (case_id,)
        ).fetchall()
    }


def case_proposal_ids(conn: sqlite3.Connection, case_id: str) -> set[str]:
    return {
        r["proposal_id"]
        for r in conn.execute(
            "SELECT proposal_id FROM case_origins WHERE case_id=? AND proposal_id IS NOT NULL",
            (case_id,),
        ).fetchall()
    }


def clause_placement(conn: sqlite3.Connection, clause_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM clause_placements WHERE clause_id=?", (clause_id,)
    ).fetchone()
    if row is None:
        raise DomainError(f"条款 {clause_id} 无归属记录", 500)
    return row


def record_event(conn: sqlite3.Connection, kind: str, payload: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO events(at, kind, payload) VALUES (?,?,?)",
        (now_iso(), kind, json.dumps(payload, ensure_ascii=False)),
    )


# ---------- 补交许可 ----------

def active_grants(conn: sqlite3.Connection, case_id: str) -> list[sqlite3.Row]:
    """该子案当前仍在期限内的补交许可（子案级 + 来源议案级）。"""
    now = now_iso()
    proposal_ids = case_proposal_ids(conn, case_id)
    rows = list(
        conn.execute(
            """
            SELECT * FROM late_grants
            WHERE deadline > ? AND (
                (scope_type='case' AND scope_id=?)
                OR (scope_type='proposal' AND scope_id IN (SELECT value FROM json_each(?)))
            )
            """,
            (now, case_id, json.dumps(list(proposal_ids))),
        ).fetchall()
    )
    return rows


def has_active_grant(
    conn: sqlite3.Connection, scope_type: str, scope_id: str, resident_id: str
) -> Optional[sqlite3.Row]:
    now = now_iso()
    if scope_type == "case":
        return conn.execute(
            """
            SELECT * FROM late_grants
            WHERE scope_type='case' AND scope_id=? AND resident_id=? AND deadline > ?
            """,
            (scope_id, resident_id, now),
        ).fetchone()
    # 议案级
    return conn.execute(
        """
        SELECT * FROM late_grants
        WHERE scope_type='proposal' AND scope_id=? AND resident_id=? AND deadline > ?
        """,
        (scope_id, resident_id, now),
    ).fetchone()


# ---------- 听证结论 ----------

def _latest_restatements(
    conn: sqlite3.Connection, material_ids: list[str]
) -> dict[tuple[str, str], sqlite3.Row]:
    if not material_ids:
        return {}
    placeholders = ",".join("?" for _ in material_ids)
    rows = conn.execute(
        f"""
        SELECT * FROM restatements
        WHERE material_id IN ({placeholders})
        ORDER BY created_at ASC, id ASC
        """,
        material_ids,
    ).fetchall()
    latest: dict[tuple[str, str], sqlite3.Row] = {}
    for row in rows:  # 按时间升序，后者覆盖
        latest[(row["material_id"], row["clause_id"])] = row
    return latest


def _eligible_materials(
    conn: sqlite3.Connection, clause_ids: set[str]
) -> list[sqlite3.Row]:
    if not clause_ids:
        return []
    placeholders = ",".join("?" for _ in clause_ids)
    return conn.execute(
        f"""
        SELECT DISTINCT m.* FROM materials m
        JOIN material_clauses mc ON mc.material_id = m.id
        WHERE mc.clause_id IN ({placeholders})
        """,
        list(clause_ids),
    ).fetchall()


def _material_clause_ids(conn: sqlite3.Connection, material_id: str) -> set[str]:
    return {
        r["clause_id"]
        for r in conn.execute(
            "SELECT clause_id FROM material_clauses WHERE material_id=?",
            (material_id,),
        ).fetchall()
    }


def compute_hearing(conn: sqlite3.Connection, case_id: str) -> dict[str, Any]:
    """针对某子案"当时的材料"计算听证结论，结论带轮次号。"""
    case = get_case(conn, case_id)
    clauses = case_clauses(conn, case_id)
    clause_ids = {c["id"] for c in clauses}
    materials = _eligible_materials(conn, clause_ids)
    restated = _latest_restatements(conn, [m["id"] for m in materials])

    waivers = {
        r["resident_id"]
        for r in conn.execute(
            "SELECT resident_id FROM waivers WHERE case_id=? AND round_no=?",
            (case_id, case["round_no"]),
        ).fetchall()
    }

    # 每位居民的条款立场，多份材料冲突时：反对 > 放弃 > 支持，同级取时间最新
    positions: dict[str, dict[str, dict[str, Any]]] = {}
    pending: dict[str, list[dict[str, str]]] = {}
    deferred: list[dict[str, Any]] = []
    affected: set[str] = set()

    for mat in materials:
        # 注意：必须取材料的全量条款，而不是与子案的交集，
        # 否则连带意见的"全部条款仍同案"判断会失真
        mat_clause_ids = _material_clause_ids(conn, mat["id"])
        touched = mat_clause_ids & clause_ids
        if not touched:
            continue
        resident = mat["resident_id"]
        affected.add(resident)

        if mat["is_deferred"]:
            deferred.append(
                {
                    "material_id": mat["id"],
                    "resident_id": resident,
                    "reason": mat["deferred_reason"],
                    "clause_ids": sorted(mat_clause_ids),
                }
            )
            continue

        if mat["kind"] == "per_clause":
            for cid in sorted(touched):
                rst = restated.get((mat["id"], cid))
                if rst is not None:
                    entry = {
                        "position": rst["position"],
                        "source": "restatement",
                        "material_id": mat["id"],
                        "at": rst["created_at"],
                    }
                else:
                    entry = {
                        "position": "support",
                        "source": "material",
                        "material_id": mat["id"],
                        "at": mat["submitted_at"],
                    }
                positions.setdefault(resident, {})
                _merge_position(positions[resident], cid, entry)
            continue

        # bundled 连带意见
        # "同案"按该子案的条款成员判断，重组后可据此自动重新生效
        co_located = mat_clause_ids.issubset(clause_ids)

        if co_located:
            for cid in sorted(mat_clause_ids):
                rst = restated.get((mat["id"], cid))
                if rst is not None:
                    entry = {
                        "position": rst["position"],
                        "source": "restatement",
                        "material_id": mat["id"],
                        "at": rst["created_at"],
                    }
                else:
                    entry = {
                        "position": "support",
                        "source": "bundled_material",
                        "material_id": mat["id"],
                        "at": mat["submitted_at"],
                    }
                positions.setdefault(resident, {})
                _merge_position(positions[resident], cid, entry)
        else:
            unresolved = []
            for cid in sorted(touched):
                rst = restated.get((mat["id"], cid))
                if rst is not None:
                    positions.setdefault(resident, {})
                    _merge_position(
                        positions[resident],
                        cid,
                        {
                            "position": rst["position"],
                            "source": "restatement",
                            "material_id": mat["id"],
                            "at": rst["created_at"],
                        },
                    )
                else:
                    unresolved.append(cid)
            if unresolved:
                pending.setdefault(resident, []).append(
                    {"material_id": mat["id"], "clause_ids": unresolved}
                )

    # 居民级别状态
    resident_records = []
    pending_residents = []
    waived_residents = []
    for resident in sorted(affected):
        if resident in waivers:
            # 已整体放弃即完成表态，不再视为待重述，也不算任何支持
            waived_residents.append(resident)
            resident_records.append(
                {"resident_id": resident, "status": "waived", "positions": []}
            )
            continue
        if resident in pending:
            pending_residents.append(resident)
            resident_records.append(
                {
                    "resident_id": resident,
                    "status": "pending_restatement",
                    "pending": pending[resident],
                    "positions": _position_list(positions.get(resident, {})),
                }
            )
        else:
            resident_records.append(
                {
                    "resident_id": resident,
                    "status": "stated",
                    "positions": _position_list(positions.get(resident, {})),
                }
            )

    # 条款支持统计（立场来源可追溯到原材料/重述）
    clause_support = []
    for clause in clauses:
        supporters = []
        for resident, pmap in positions.items():
            if resident in waivers:
                continue
            if pmap.get(clause["id"], {}).get("position") == "support":
                supporters.append(resident)
        clause_support.append(
            {
                "clause_id": clause["id"],
                "code": clause["code"],
                "supporter_resident_ids": sorted(supporters),
                "support_count": len(supporters),
            }
        )

    grants = [
        {
            "grant_id": g["id"],
            "resident_id": g["resident_id"],
            "scope_type": g["scope_type"],
            "scope_id": g["scope_id"],
            "deadline": g["deadline"],
        }
        for g in active_grants(conn, case_id)
    ]
    # active_grants 已按 deadline > 当前时间过滤，这里全部构成阻塞
    grant_blocking = grants

    blockers = []
    if pending_residents:
        blockers.append("pending_restatement")
    if grant_blocking:
        blockers.append("open_late_submission_window")

    return {
        "case_id": case_id,
        "case_round": case["round_no"],
        "case_status": case["status"],
        "clause_ids": [c["id"] for c in clauses],
        "residents": resident_records,
        "clause_support": clause_support,
        "pending_resident_ids": sorted(pending_residents),
        "waived_resident_ids": sorted(waived_residents),
        "open_late_grants": grants,
        "deferred_to_next_round": deferred,
        "publish_blocked": bool(blockers),
        "blockers": blockers,
    }


def _merge_position(
    pmap: dict[str, dict[str, Any]], cid: str, entry: dict[str, Any]
) -> None:
    old = pmap.get(cid)
    if old is None:
        pmap[cid] = entry
        return
    new_rank = POSITION_RANK[entry["position"]]
    old_rank = POSITION_RANK[old["position"]]
    if (new_rank, entry["at"]) > (old_rank, old["at"]):
        pmap[cid] = entry


def _position_list(pmap: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"clause_id": cid, **entry}
        for cid, entry in sorted(pmap.items())
    ]


def is_affected_resident(
    conn: sqlite3.Connection, case_id: str, resident_id: str
) -> bool:
    ids = case_clause_ids(conn, case_id)
    if not ids:
        return False
    placeholders = ",".join("?" for _ in ids)
    row = conn.execute(
        f"""
        SELECT 1 FROM materials m
        JOIN material_clauses mc ON mc.material_id = m.id
        WHERE mc.clause_id IN ({placeholders}) AND m.resident_id=?
        LIMIT 1
        """,
        list(ids) + [resident_id],
    ).fetchone()
    return row is not None
