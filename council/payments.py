"""合同付款与对账的纯领域规则（仅标准库）。

资金不变量（所有写操作在同一 SQLite 事务内校验，保证整项生效或拒绝）：

1. 账户 ``已付 + 待确认 <= 总额度``，任何时候不得透支；
2. 每个账户扣除已付/待确认后的剩余额度 ``H[a]``，必须能在各合同
   ``allowed`` 账户集合内，同时覆盖所有**未结项**合同的未请款金额 ``U[c]``。

第二条是一个带可选账户边的二分容量匹配问题（源→合同，容量 U；
合同→其可用账户，容量不限；账户→汇，容量 H）。用整数最大流判定：
``maxflow == Σ U`` 当且仅当存在一种调配方案。未请款承诺从不落库为
某账户的固定占用，因此每次判定都按当前真实余额重新求解——不会因为
早先指令的分摊而错误拒绝本可覆盖的新合同/新额度。

已发出指令的明细分摊是固定的：它们以 pending/success 状态计入
``已付+待确认``，直接压缩对应账户的 H，不再参与"未请款"需求。
"""
from __future__ import annotations

import re
from typing import Any

from .domain import DomainError

# 金额一律整数分；设一个现实上限，避免 SQLite 64 位整数边界问题。
MAX_AMOUNT_CENTS = 10**15
REQUEST_NO_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,40}$")
ITEM_CODE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,40}$")
DETAIL_STATUSES = ("pending", "success", "failed")
REPORT_RESULTS = ("success", "failed")


def strict_cents(value: Any, field: str, *, positive: bool = False) -> int:
    """严格整数分校验：拒绝 bool、浮点、字符串、负数与越界值。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise DomainError(f"{field} 必须是整数分（整数）", 400)
    if positive:
        if value <= 0:
            raise DomainError(f"{field} 必须为正整数分", 400)
    elif value < 0:
        raise DomainError(f"{field} 不能为负", 400)
    if value > MAX_AMOUNT_CENTS:
        raise DomainError(f"{field} 超出允许上限 {MAX_AMOUNT_CENTS} 分", 400)
    return value


def validate_request_no(request_no: Any) -> str:
    if not isinstance(request_no, str) or not REQUEST_NO_RE.match(request_no):
        raise DomainError(
            "request_no 必填，且只能含字母、数字、下划线、点、连字符（≤64）", 400
        )
    return request_no


def validate_account_id(account_id: Any) -> str:
    if not isinstance(account_id, str) or not ACCOUNT_ID_RE.match(account_id):
        raise DomainError(
            "account_id 只能含字母、数字、下划线、点、连字符（1-40）", 400
        )
    return account_id


def validate_item_code(item_code: Any) -> str:
    if not isinstance(item_code, str) or not ITEM_CODE_RE.match(item_code):
        raise DomainError(
            "工项编号只能含字母、数字、下划线、点、连字符（1-40）", 400
        )
    return item_code


def item_cycle_path(prereqs: dict[str, list[str]]) -> list[str] | None:
    """在"工项→直接前置工项"图中找一条环路（无环返回 None）。

    以颜色标记做深度优先遍历；遇到仍在栈上的节点即说明成环，返回
    从环入口到重复节点的路径（含两端），便于错误信息直接指出环。
    """
    color: dict[str, int] = {}
    stack: list[str] = []

    def dfs(node: str) -> list[str] | None:
        color[node] = 1
        stack.append(node)
        for dep in prereqs.get(node, []):
            c = color.get(dep, 0)
            if c == 0:
                found = dfs(dep)
                if found is not None:
                    return found
            elif c == 1:
                idx = stack.index(dep)
                return stack[idx:] + [dep]
        stack.pop()
        color[node] = 2
        return None

    for node in prereqs:
        if color.get(node, 0) == 0:
            found = dfs(node)
            if found is not None:
                return found
    return None


class _Edge:
    __slots__ = ("to", "rev", "cap", "init_cap")

    def __init__(self, to: int, rev: int, cap: int):
        self.to = to
        self.rev = rev
        self.cap = cap
        self.init_cap = cap


class _Dinic:
    """整数容量 Dinic 最大流；容量均为整数分，流量也是整数分。"""

    def __init__(self, n: int):
        self.g: list[list[_Edge]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int) -> _Edge:
        fwd = _Edge(v, len(self.g[v]), cap)
        rev = _Edge(u, len(self.g[u]), 0)
        fwd.rev = len(self.g[v])
        rev.rev = len(self.g[u])
        self.g[u].append(fwd)
        self.g[v].append(rev)
        return fwd

    def max_flow(self, s: int, t: int) -> int:
        n = len(self.g)
        total = 0
        INF = 10**30
        while True:
            level = [-1] * n
            level[s] = 0
            queue = [s]
            for u in queue:
                for e in self.g[u]:
                    if e.cap > 0 and level[e.to] < 0:
                        level[e.to] = level[u] + 1
                        queue.append(e.to)
            if level[t] < 0:
                return total
            it = [0] * n

            def dfs(u: int, pushed: int) -> int:
                if u == t:
                    return pushed
                while it[u] < len(self.g[u]):
                    e = self.g[u][it[u]]
                    if e.cap > 0 and level[e.to] == level[u] + 1:
                        sent = dfs(e.to, min(pushed, e.cap))
                        if sent:
                            e.cap -= sent
                            self.g[e.to][e.rev].cap += sent
                            return sent
                    it[u] += 1
                return 0

            while True:
                sent = dfs(s, INF)
                if not sent:
                    break
                total += sent


def coverage_solve(
    headroom: dict[str, int],
    demands: list[dict[str, Any]],
) -> dict[str, Any]:
    """判定剩余额度能否覆盖全部未结项合同的未请款金额。

    参数:
        headroom: ``{account_id: H_a}``，H_a = 额度 - 已付 - 待确认，须 ≥ 0。
        demands:  ``[{"contract_id", "amount": U_c, "allowed": [account_id,...]}]``。

    返回:
        ``{"feasible", "need", "flow", "shortfall",
           "assignment": {(contract_id, account_id): amount}}``
        assignment 给出一组可行调配（仅用于诊断展示与服务端自动分摊）。
    """
    accounts = sorted(headroom)
    acct_index = {a: i for i, a in enumerate(accounts)}
    valid_demands = [
        d for d in demands if d["amount"] > 0 and d["allowed"]
    ]
    need = sum(d["amount"] for d in demands)

    # 节点：S=0；合同节点 1..m；账户节点 1+m..1+m+n-1；T 最后
    m = len(valid_demands)
    n = len(accounts)
    s = 0
    c0 = 1
    a0 = c0 + m
    t = a0 + n
    dinic = _Dinic(t + 1)

    contract_edges: list[tuple[str, _Edge]] = []
    for i, d in enumerate(valid_demands):
        cnode = c0 + i
        dinic.add_edge(s, cnode, d["amount"])
        for aid in sorted(set(d["allowed"])):
            if aid not in acct_index:
                # 合同引用了不存在/未登记账户：按不可达处理（调用方应已校验）
                continue
            anode = a0 + acct_index[aid]
            edge = dinic.add_edge(cnode, anode, d["amount"])
            contract_edges.append((d["contract_id"], aid, edge))  # type: ignore[arg-type]
    for aid in accounts:
        dinic.add_edge(a0 + acct_index[aid], t, max(0, headroom[aid]))

    flow = dinic.max_flow(s, t)

    assignment: dict[tuple[str, str], int] = {}
    for cid, aid, edge in contract_edges:
        used = edge.init_cap - edge.cap
        if used > 0:
            assignment[(cid, aid)] = used

    return {
        "feasible": flow == need,
        "need": need,
        "flow": flow,
        "shortfall": max(0, need - flow),
        "assignment": assignment,
    }


def auto_allocation(
    headroom: dict[str, int],
    demands: list[dict[str, Any]],
    contract_id: str,
    amount: int,
) -> list[tuple[str, int]]:
    """在当前可行覆盖方案中，为某合同的一笔请款挑选固定分摊。

    取该合同在可行流中的调配量，按账户顺序截取至多 ``amount`` 分。
    这样落账后（该部分转为固定待确认、合同未请款额等额下降），
    剩余承诺仍有可行覆盖（见模块文档的不变量证明）。
    """
    result = coverage_solve(headroom, demands)
    if not result["feasible"]:
        raise DomainError("当前资金覆盖本身不可行，无法自动分摊请款", 409)
    plan: dict[str, int] = {}
    for (cid, aid), amt in result["assignment"].items():
        if cid == contract_id:
            plan[aid] = plan.get(aid, 0) + amt
    allocation: list[tuple[str, int]] = []
    left = amount
    for aid in sorted(plan):
        take = min(left, plan[aid])
        if take > 0:
            allocation.append((aid, take))
            left -= take
        if left == 0:
            break
    if left > 0:
        raise DomainError(
            f"自动分摊失败：合同 {contract_id} 的可行调配不足 {amount} 分", 409
        )
    return allocation
