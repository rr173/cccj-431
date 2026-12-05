"""SQLite 持久化层。

只用标准库。所有写操作在 app 层的全局写锁内进行，配合 SQLite 的
SERIALIZABLE 事务，保证拆并案、名册复核、开票等动作读到的票箱与
听证结论始终属于同一轮（同一 case_round）。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('collecting', 'closed')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS clauses (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES proposals(id),
    code TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (proposal_id, code)
);

-- 条款当前归属（稳定编号，全局唯一；一个条款同一时刻只能归一个议案/子案）
CREATE TABLE IF NOT EXISTS clause_placements (
    clause_id TEXT PRIMARY KEY REFERENCES clauses(id),
    scope_type TEXT NOT NULL CHECK (scope_type IN ('proposal', 'case')),
    scope_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vote_cases (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('active', 'opened', 'superseded')),
    round_no INTEGER NOT NULL,
    superseded_by TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cases_status ON vote_cases(status);

CREATE TABLE IF NOT EXISTS case_origins (
    case_id TEXT NOT NULL REFERENCES vote_cases(id),
    proposal_id TEXT REFERENCES proposals(id),
    source_case_id TEXT REFERENCES vote_cases(id),
    PRIMARY KEY (case_id, proposal_id, source_case_id)
);

CREATE TABLE IF NOT EXISTS case_clauses (
    case_id TEXT NOT NULL REFERENCES vote_cases(id),
    clause_id TEXT NOT NULL REFERENCES clauses(id),
    PRIMARY KEY (case_id, clause_id)
);
CREATE INDEX IF NOT EXISTS idx_case_clauses_clause ON case_clauses(clause_id);

CREATE TABLE IF NOT EXISTS materials (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES proposals(id),
    case_id TEXT REFERENCES vote_cases(id),
    resident_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('per_clause', 'bundled')),
    submitted_at TEXT NOT NULL,
    is_deferred INTEGER NOT NULL DEFAULT 0,
    deferred_reason TEXT,
    original_scope_snapshot TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_materials_resident ON materials(resident_id);
CREATE INDEX IF NOT EXISTS idx_materials_proposal ON materials(proposal_id);

CREATE TABLE IF NOT EXISTS material_clauses (
    material_id TEXT NOT NULL REFERENCES materials(id),
    clause_id TEXT NOT NULL REFERENCES clauses(id),
    PRIMARY KEY (material_id, clause_id)
);

-- 连带意见被拆开后的重述（只对明确覆盖的条款生效；逐条重述优先）
CREATE TABLE IF NOT EXISTS restatements (
    id TEXT PRIMARY KEY,
    material_id TEXT NOT NULL REFERENCES materials(id),
    clause_id TEXT NOT NULL REFERENCES clauses(id),
    position TEXT NOT NULL CHECK (position IN ('support', 'oppose', 'abandon')),
    resident_id TEXT NOT NULL,
    case_round_no INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (material_id, clause_id, created_at)
);
CREATE INDEX IF NOT EXISTS idx_rest_mat ON restatements(material_id);

-- 居民对某个（轮次的）子案整体放弃表态：一次即可
CREATE TABLE IF NOT EXISTS waivers (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES vote_cases(id),
    round_no INTEGER NOT NULL,
    resident_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (case_id, round_no, resident_id)
);

-- 获准补交及期限
CREATE TABLE IF NOT EXISTS late_grants (
    id TEXT PRIMARY KEY,
    scope_type TEXT NOT NULL CHECK (scope_type IN ('proposal', 'case')),
    scope_id TEXT NOT NULL,
    resident_id TEXT NOT NULL,
    deadline TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_grants ON late_grants(scope_type, scope_id, resident_id);

CREATE TABLE IF NOT EXISTS roster_members (
    case_id TEXT NOT NULL REFERENCES vote_cases(id),
    member_id TEXT NOT NULL,
    name TEXT,
    PRIMARY KEY (case_id, member_id)
);

CREATE TABLE IF NOT EXISTS ballots (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES vote_cases(id),
    member_id TEXT NOT NULL,
    vote TEXT NOT NULL CHECK (vote IN ('yes', 'no', 'abstain')),
    case_round_at_cast INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (case_id, member_id)
);

CREATE TABLE IF NOT EXISTS openings (
    case_id TEXT PRIMARY KEY REFERENCES vote_cases(id),
    case_round_no INTEGER NOT NULL,
    hearing_json TEXT NOT NULL,
    roster_json TEXT NOT NULL,
    expected_count INTEGER NOT NULL,
    yes_count INTEGER NOT NULL,
    no_count INTEGER NOT NULL,
    abstain_count INTEGER NOT NULL,
    passed INTEGER NOT NULL,
    opened_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL
);

-- ============ 合同付款与对账 ============
-- 共用资金账户：quota 为总额度（整数分）。已付/待确认均由
-- payment_details 的终态实时汇总，不另存冗余余额，避免对账偏差。
CREATE TABLE IF NOT EXISTS fund_accounts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    quota INTEGER NOT NULL CHECK (quota >= 0),
    created_at TEXT NOT NULL
);

-- 执行合同：只能挂在已开票且 passed=1 的子案条款上；
-- 承诺金额一律整数分。status=open 可请款，closed 停止新请款并释放未请款承诺。
CREATE TABLE IF NOT EXISTS contracts (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES vote_cases(id),
    clause_id TEXT NOT NULL REFERENCES clauses(id),
    payee TEXT NOT NULL,
    commitment INTEGER NOT NULL CHECK (commitment > 0),
    status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
    released_unrequested INTEGER NOT NULL DEFAULT 0 CHECK (released_unrequested >= 0),
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_contracts_case ON contracts(case_id);
CREATE INDEX IF NOT EXISTS idx_contracts_status ON contracts(status);

-- 每份合同允许调配的账户集合（登记时固定；未请款承诺可在其中任意调配）
CREATE TABLE IF NOT EXISTS contract_accounts (
    contract_id TEXT NOT NULL REFERENCES contracts(id),
    account_id TEXT NOT NULL REFERENCES fund_accounts(id),
    PRIMARY KEY (contract_id, account_id)
);
CREATE INDEX IF NOT EXISTS idx_contract_accounts_account ON contract_accounts(account_id);

-- 请款指令：(合同, 请求编号) 唯一，是调用方的幂等键；
-- 同号同额重送取回原指令，同号异额拒绝。
CREATE TABLE IF NOT EXISTS payment_instructions (
    id TEXT PRIMARY KEY,
    contract_id TEXT NOT NULL REFERENCES contracts(id),
    request_no TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    created_at TEXT NOT NULL,
    UNIQUE (contract_id, request_no)
);
CREATE INDEX IF NOT EXISTS idx_instructions_contract ON payment_instructions(contract_id);

-- 指令的付款明细：发出时分摊到账户即固定；status 为财务回报的终态。
-- pending=已发待确认（计入账户待确认款）；success=已付；failed=失败（释放）。
CREATE TABLE IF NOT EXISTS payment_details (
    id TEXT PRIMARY KEY,
    instruction_id TEXT NOT NULL REFERENCES payment_instructions(id),
    contract_id TEXT NOT NULL REFERENCES contracts(id),
    line_no INTEGER NOT NULL,
    account_id TEXT NOT NULL REFERENCES fund_accounts(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL CHECK (status IN ('pending', 'success', 'failed')),
    created_at TEXT NOT NULL,
    reported_at TEXT,
    UNIQUE (instruction_id, line_no)
);
CREATE INDEX IF NOT EXISTS idx_details_account ON payment_details(account_id);
CREATE INDEX IF NOT EXISTS idx_details_contract ON payment_details(contract_id);
CREATE INDEX IF NOT EXISTS idx_details_status ON payment_details(status);

-- ============ 分项验收（合同工项清单 / 验收单 / 整改） ============
-- 工项清单随合同登记一次性生效，之后不可增删改；price 与 commitment 合计一致。
CREATE TABLE IF NOT EXISTS contract_items (
    contract_id TEXT NOT NULL REFERENCES contracts(id),
    item_code TEXT NOT NULL,
    price INTEGER NOT NULL CHECK (price > 0),
    seq INTEGER NOT NULL,
    PRIMARY KEY (contract_id, item_code),
    UNIQUE (contract_id, seq)
);

-- 同一合同内的直接前置关系（不能成环；登记时校验）。
CREATE TABLE IF NOT EXISTS contract_item_deps (
    contract_id TEXT NOT NULL,
    item_code TEXT NOT NULL,
    prereq_code TEXT NOT NULL,
    PRIMARY KEY (contract_id, item_code, prereq_code),
    FOREIGN KEY (contract_id, item_code)
        REFERENCES contract_items(contract_id, item_code),
    FOREIGN KEY (contract_id, prereq_code)
        REFERENCES contract_items(contract_id, item_code)
);
CREATE INDEX IF NOT EXISTS idx_item_deps_prereq
    ON contract_item_deps(contract_id, prereq_code);

-- 验收单：valid=当前有效；revoked=被办事员按单撤销；
-- invalidated=因上游验收单失效而连带失效（不可自动恢复）。
-- 所有行与依据永久保留；同一工项同一时刻至多一张 valid。
CREATE TABLE IF NOT EXISTS acceptance_certificates (
    id TEXT PRIMARY KEY,
    contract_id TEXT NOT NULL REFERENCES contracts(id),
    item_code TEXT NOT NULL,
    inspection_record TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('valid', 'revoked', 'invalidated')),
    issued_at TEXT NOT NULL,
    revoked_at TEXT,
    revoked_reason TEXT,
    invalidated_at TEXT,
    invalidated_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_accept_contract_item
    ON acceptance_certificates(contract_id, item_code, issued_at);
CREATE UNIQUE INDEX IF NOT EXISTS uniq_valid_acceptance
    ON acceptance_certificates(contract_id, item_code)
    WHERE status = 'valid';

-- 签发时依据的直接前置工项验收单（原依据永久保留）。
CREATE TABLE IF NOT EXISTS acceptance_bases (
    certificate_id TEXT NOT NULL REFERENCES acceptance_certificates(id),
    prereq_item_code TEXT NOT NULL,
    prereq_certificate_id TEXT NOT NULL REFERENCES acceptance_certificates(id),
    PRIMARY KEY (certificate_id, prereq_item_code)
);
CREATE INDEX IF NOT EXISTS idx_accept_bases_prereq
    ON acceptance_bases(prereq_certificate_id);

-- 指令所覆盖的工项：签发当时固定记录验收单号，后续撤销/复验不改本表。
CREATE TABLE IF NOT EXISTS payment_instruction_items (
    instruction_id TEXT NOT NULL REFERENCES payment_instructions(id),
    line_no INTEGER NOT NULL,
    item_code TEXT NOT NULL,
    acceptance_id TEXT NOT NULL REFERENCES acceptance_certificates(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    PRIMARY KEY (instruction_id, item_code),
    UNIQUE (instruction_id, line_no)
);

-- 每条财务付款明细对各工项的占用份额（成功/待确认/失败按这里逐工项累计）。
CREATE TABLE IF NOT EXISTS payment_detail_items (
    detail_id TEXT NOT NULL REFERENCES payment_details(id),
    contract_id TEXT NOT NULL REFERENCES contracts(id),
    item_code TEXT NOT NULL,
    acceptance_id TEXT NOT NULL REFERENCES acceptance_certificates(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    PRIMARY KEY (detail_id, item_code)
);
CREATE INDEX IF NOT EXISTS idx_detail_items_contract_item
    ON payment_detail_items(contract_id, item_code);

-- ============ 工作日路网 / 封路通告 / 施工占道许可 ============
-- 每个工作日登记一张固定路网：道路为无向边，两端点即节点；
-- 出入口在初始路网中必须都能到达外部接入点。时间一律为当天整数分钟，
-- 区间左闭右开 [start, end)，1440 为日终。
CREATE TABLE IF NOT EXISTS workdays (
    id TEXT PRIMARY KEY,
    external_point TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS road_segments (
    workday_id TEXT NOT NULL REFERENCES workdays(id),
    road_id TEXT NOT NULL,
    endpoint_a TEXT NOT NULL,
    endpoint_b TEXT NOT NULL,
    PRIMARY KEY (workday_id, road_id)
);

CREATE TABLE IF NOT EXISTS workday_entrances (
    workday_id TEXT NOT NULL REFERENCES workdays(id),
    node_id TEXT NOT NULL,
    PRIMARY KEY (workday_id, node_id)
);

-- 预定封路通告：可覆盖多段道路与多个时间段。status=active 的通告
-- 取并集生效；撤销只解除该通告自身覆盖，重叠的其他通告仍然有效。
-- 整份更换时保留历史版本（closure_notices.revision 递增）。
CREATE TABLE IF NOT EXISTS closure_notices (
    id TEXT PRIMARY KEY,
    workday_id TEXT NOT NULL REFERENCES workdays(id),
    status TEXT NOT NULL CHECK (status IN ('active', 'revoked')),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revoked_at TEXT,
    revoke_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_closures_workday
    ON closure_notices(workday_id, status);

CREATE TABLE IF NOT EXISTS closure_notice_roads (
    notice_id TEXT NOT NULL REFERENCES closure_notices(id),
    road_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY (notice_id, road_id)
);

CREATE TABLE IF NOT EXISTS closure_notice_intervals (
    notice_id TEXT NOT NULL REFERENCES closure_notices(id),
    seq INTEGER NOT NULL,
    start_min INTEGER NOT NULL,
    end_min INTEGER NOT NULL,
    PRIMARY KEY (notice_id, seq)
);

-- 整份更换封路通告时保留被替换版本，原覆盖范围可追溯。
CREATE TABLE IF NOT EXISTS closure_notice_revisions (
    notice_id TEXT NOT NULL REFERENCES closure_notices(id),
    revision INTEGER NOT NULL,
    roads_json TEXT NOT NULL,
    intervals_json TEXT NOT NULL,
    replaced_at TEXT NOT NULL,
    PRIMARY KEY (notice_id, revision)
);

-- 工程条款：每项申请必须关联一个已公布通过的子案条款。
CREATE TABLE IF NOT EXISTS work_terms (
    id TEXT PRIMARY KEY,
    workday_id TEXT NOT NULL REFERENCES workdays(id),
    case_id TEXT NOT NULL REFERENCES vote_cases(id),
    clause_id TEXT NOT NULL REFERENCES clauses(id),
    title TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_work_terms_workday ON work_terms(workday_id);

CREATE TABLE IF NOT EXISTS work_term_roads (
    term_id TEXT NOT NULL REFERENCES work_terms(id),
    road_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY (term_id, road_id)
);

-- 备选施工时段（按偏好排列，seq=0 最优先）。
CREATE TABLE IF NOT EXISTS work_term_windows (
    term_id TEXT NOT NULL REFERENCES work_terms(id),
    seq INTEGER NOT NULL,
    start_min INTEGER NOT NULL,
    end_min INTEGER NOT NULL,
    PRIMARY KEY (term_id, seq)
);

-- 施工占道申请：办事员一次签发时按受理顺序逐项比较备选，取首个可行组合；
-- 无法为整批找到安排时整批不签发（申请记录也不留）。
CREATE TABLE IF NOT EXISTS work_applications (
    id TEXT PRIMARY KEY,
    workday_id TEXT NOT NULL REFERENCES workdays(id),
    term_id TEXT NOT NULL REFERENCES work_terms(id),
    seq INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

-- 许可：签发后条款、道路、时段与受理顺序固定；撤销仅改本行状态。
CREATE TABLE IF NOT EXISTS permits (
    id TEXT PRIMARY KEY,
    workday_id TEXT NOT NULL REFERENCES workdays(id),
    application_id TEXT NOT NULL REFERENCES work_applications(id),
    term_id TEXT NOT NULL REFERENCES work_terms(id),
    case_id TEXT NOT NULL,
    clause_id TEXT NOT NULL,
    start_min INTEGER NOT NULL,
    end_min INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'revoked')),
    issued_at TEXT NOT NULL,
    revoked_at TEXT,
    revoke_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uniq_active_permit_application
    ON permits(application_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_permits_workday ON permits(workday_id, status);

CREATE TABLE IF NOT EXISTS permit_roads (
    permit_id TEXT NOT NULL REFERENCES permits(id),
    road_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY (permit_id, road_id)
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    # check_same_thread=False：配合 app 层全局写锁串行化所有访问
    conn = sqlite3.connect(
        db_path, timeout=30, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
