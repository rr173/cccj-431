"""施工占道许可的纯领域算法（仅标准库）。

时间与路网约定：

- 一个工作日用整数分钟 ``0..1440`` 表示，任何时段都是左闭右开
  ``[start, end)``，``1440`` 为日终，因此分钟 ``1440`` 本身不属于任何时段；
- 道路是无向边，每段道路有独立编号和两个端点；出入口必须能在**初始路网**
  中到达指定的外部接入点；
- 封路通告可以覆盖多段道路与多个时段，所有有效通告按并集生效；撤销一份
  通告只解除它自己的覆盖，重叠的其他通告仍然生效；
- 施工占道许可选定一个完整时段；同一道路上，施工不得与任何其他施工或
  有效封路通告在时间上重叠；
- 全天任意分钟，去掉当时封闭/被施工占用的道路后，所有出入口仍须能到达
  外部接入点。可通行路径允许随时间变化。

本模块只做校验、占道冲突判定、全天连通性判定与 BFS 实际路径计算，不直接
访问 SQLite，便于并发/重启后的确定性重算。
"""
from __future__ import annotations

from collections import deque
from typing import Any

from .domain import DomainError

MINUTES_PER_DAY = 1440
MAX_ID_LEN = 64


# ---------- 输入校验 ----------

def _strict_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DomainError(f"{field} 必须是整数分钟", 400)
    return value


def parse_interval(raw: Any, field: str = "interval") -> dict[str, int]:
    """解析左闭右开时段 ``[start, end)``。"""
    if not isinstance(raw, dict):
        raise DomainError(f"{field} 必须是 {{start, end}} 对象", 400)
    start = raw.get("start", raw.get("start_min"))
    end = raw.get("end", raw.get("end_min"))
    if start is None or end is None:
        raise DomainError(f"{field} 必须包含 start 与 end（整数分钟）", 400)
    start = _strict_int(start, f"{field}.start")
    end = _strict_int(end, f"{field}.end")
    if not (0 <= start < end <= MINUTES_PER_DAY):
        raise DomainError(
            f"{field} 必须是当天整数分钟区间 0 ≤ start < end ≤ "
            f"{MINUTES_PER_DAY}（左闭右开，1440 为日终）",
            400,
        )
    return {"start": start, "end": end}


def parse_intervals(raw: Any, field: str = "intervals") -> list[dict[str, int]]:
    if not isinstance(raw, list) or not raw:
        raise DomainError(f"{field} 必须是非空数组", 400)
    return [parse_interval(x, f"{field}[{i}]") for i, x in enumerate(raw)]


def validate_ref_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DomainError(f"{field} 必填且必须是非空字符串", 400)
    value = value.strip()
    if len(value) > MAX_ID_LEN:
        raise DomainError(f"{field} 过长（≤{MAX_ID_LEN} 字符）", 400)
    return value


def parse_roads(raw: Any, known_roads: set[str] | None, field: str = "roads") -> list[str]:
    """道路编号去重并校验存在性（登记路网时 known_roads 传 None）。"""
    if not isinstance(raw, list) or not raw:
        raise DomainError(f"{field} 必须是非空数组", 400)
    roads: list[str] = []
    for i, value in enumerate(raw):
        rid = validate_ref_id(value, f"{field}[{i}]")
        if known_roads is not None and rid not in known_roads:
            raise DomainError(f"道路 {rid} 不在该工作日路网中", 422)
        if rid not in roads:
            roads.append(rid)
    return roads


def parse_network(body: dict) -> dict[str, Any]:
    """解析路网登记请求。"""
    external = validate_ref_id(body.get("external_point"), "external_point")

    raw_rods = body.get("roads")
    if not isinstance(raw_rods, list) or not raw_rods:
        raise DomainError("roads 必须是非空数组（每段道路含两端点）", 400)
    roads: dict[str, tuple[str, str]] = {}
    for i, item in enumerate(raw_rods):
        if not isinstance(item, dict):
            raise DomainError(f"roads[{i}] 必须是对象", 400)
        rid = validate_ref_id(item.get("road_id", item.get("id")), f"roads[{i}].road_id")
        if rid in roads:
            raise DomainError(f"道路编号重复: {rid}", 422)
        endpoints = item.get("endpoints")
        if isinstance(endpoints, list) and len(endpoints) == 2:
            a, b = endpoints
        else:
            a = item.get("endpoint_a", item.get("from"))
            b = item.get("endpoint_b", item.get("to"))
        a = validate_ref_id(a, f"roads[{i}].endpoint_a")
        b = validate_ref_id(b, f"roads[{i}].endpoint_b")
        if a == b:
            raise DomainError(f"道路 {rid} 的两端点不能相同（不允许自环）", 422)
        roads[rid] = (a, b)

    nodes = {n for pair in roads.values() for n in pair}
    if external not in nodes:
        raise DomainError(f"外部接入点 {external} 不在路网节点中", 422)

    entrances = parse_roads(body.get("entrances"), None, field="entrances")
    for entrance in entrances:
        if entrance != external and entrance not in nodes:
            raise DomainError(f"出入口 {entrance} 不在路网节点中", 422)

    network = {
        "roads": roads,
        "entrances": entrances,
        "external": external,
    }
    failure = connectivity_failure(network, [])
    if failure is not None:
        raise DomainError(
            f"初始路网中出入口 {failure['entrance']} 无法到达外部接入点 "
            f"{external}（缺口从第 {failure['start']} 分钟起）",
            422,
            failure,
        )
    return network


def parse_application(
    raw: Any,
    *,
    known_roads: set[str],
    term_roads: list[str] | None,
    term_windows: list[dict[str, int]] | None,
    index: int,
) -> dict[str, Any]:
    """一条申请：关联工程条款，并给出要占用的道路与按偏好排列的备选时段。

    申请可省略 roads/windows 而沿用它关联的工程条款上登记的值；若申请自己
    也给出，则以申请为准（更具体）。
    """
    if not isinstance(raw, dict):
        raise DomainError(f"applications[{index}] 必须是对象", 400)
    term_id = validate_ref_id(raw.get("term_id"), f"applications[{index}].term_id")

    if raw.get("roads") is None:
        if not term_roads:
            raise DomainError(f"applications[{index}] 未提供 roads，且关联条款无道路清单", 400)
        roads = list(term_roads)
    else:
        roads = parse_roads(raw.get("roads"), known_roads, f"applications[{index}].roads")

    if raw.get("windows") is None:
        if not term_windows:
            raise DomainError(f"applications[{index}] 未提供 windows，且关联条款无备选时段", 400)
        windows = [dict(w) for w in term_windows]
    else:
        windows = parse_intervals(raw.get("windows"), f"applications[{index}].windows")

    return {
        "index": index,
        "term_id": term_id,
        "roads": roads,
        "windows": windows,
    }


# ---------- 路网与路径 ----------

def build_adjacency(network: dict[str, Any], blocked: set[str]) -> dict[str, list[tuple[str, str]]]:
    adjacency: dict[str, list[tuple[str, str]]] = {}
    for rid, (a, b) in network["roads"].items():
        if rid in blocked:
            continue
        adjacency.setdefault(a, []).append((b, rid))
        adjacency.setdefault(b, []).append((a, rid))
    for node in adjacency:
        adjacency[node].sort(key=lambda pair: (pair[1], pair[0]))
    return adjacency


def bfs_path(
    network: dict[str, Any], blocked: set[str], entrance: str, target: str
) -> dict[str, Any] | None:
    """找一条实际可通行路径，返回道路编号序列（BFS，最短边数）。"""
    if entrance == target:
        return {"path_roads": [], "path_nodes": [entrance]}
    adjacency = build_adjacency(network, blocked)
    parent: dict[str, tuple[str | None, str | None]] = {entrance: (None, None)}
    queue: deque[str] = deque([entrance])
    while queue:
        node = queue.popleft()
        for nxt, rid in adjacency.get(node, []):
            if nxt in parent:
                continue
            parent[nxt] = (node, rid)
            if nxt == target:
                roads: list[str] = []
                nodes: list[str] = [nxt]
                cur = nxt
                while parent[cur][0] is not None:
                    prev, road = parent[cur]
                    assert prev is not None and road is not None
                    roads.append(road)
                    nodes.append(prev)
                    cur = prev
                roads.reverse()
                nodes.reverse()
                return {"path_roads": roads, "path_nodes": nodes}
            queue.append(nxt)
    return None


def all_paths_at(
    network: dict[str, Any], specs: list[dict[str, Any]], minute: int
) -> dict[str, Any]:
    """返回给定分钟各出入口的一条实际可通行路径。"""
    blocked = blocked_roads_at(specs, minute)
    paths = []
    for entrance in network["entrances"]:
        found = bfs_path(network, blocked, entrance, network["external"])
        paths.append(
            {
                "entrance": entrance,
                "reachable": found is not None,
                "path_roads": found["path_roads"] if found else [],
                "path_nodes": found["path_nodes"] if found else [],
            }
        )
    return {
        "minute": minute,
        "blocked_roads": sorted(blocked),
        "external_point": network["external"],
        "entrances": paths,
        "all_reachable": all(p["reachable"] for p in paths),
    }


# ---------- 占道冲突 ----------

def interval_overlap(a: dict[str, int], b: dict[str, int]) -> tuple[int, int] | None:
    start, end = max(a["start"], b["start"]), min(a["end"], b["end"])
    if start < end:
        return (start, end)
    return None


def find_conflicts(
    candidate: dict[str, Any],
    others: list[dict[str, Any]],
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """候选占道（{roads, intervals, label}）与已有占道对象的道路/时段重叠。

    重叠判定是严格意义上的时间交叉：半开区间相交长度 > 0。
    """
    conflicts: list[dict[str, Any]] = []
    candidate_roads = set(candidate["roads"])
    for other in others:
        common = sorted(candidate_roads & set(other["roads"]))
        if not common:
            continue
        for road in common:
            for iv1 in candidate["intervals"]:
                for iv2 in other["intervals"]:
                    overlap = interval_overlap(iv1, iv2)
                    if overlap is None:
                        continue
                    conflicts.append(
                        {
                            "road_id": road,
                            "overlap_start": overlap[0],
                            "overlap_end": overlap[1],
                            "candidate": candidate.get("label"),
                            "conflicts_with": other.get("label"),
                        }
                    )
                    if len(conflicts) >= limit:
                        return conflicts
    return conflicts


def blocked_roads_at(specs: list[dict[str, Any]], minute: int) -> set[str]:
    blocked: set[str] = set()
    for spec in specs:
        for road in spec["roads"]:
            if road in blocked:
                continue
            if any(iv["start"] <= minute < iv["end"] for iv in spec["intervals"]):
                blocked.add(road)
    return blocked


def segment_boundaries(specs: list[dict[str, Any]]) -> list[int]:
    """所有占道/封路时段的端点，加上 0 与 1440。"""
    points = {0, MINUTES_PER_DAY}
    for spec in specs:
        for iv in spec["intervals"]:
            points.add(iv["start"])
            points.add(iv["end"])
    return sorted(points)


def _segment_boundaries(specs: list[dict[str, Any]]) -> list[int]:
    return segment_boundaries(specs)


def connectivity_failure(
    network: dict[str, Any], specs: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """全天连通性判定：任一道路集合只在时段边界之间变化，按段检查即可。

    返回第一处缺口（分钟段与第一个不可达出入口），全部可达返回 None。
    """
    boundaries = _segment_boundaries(specs)
    for i in range(len(boundaries) - 1):
        start, end = boundaries[i], boundaries[i + 1]
        if start >= end:
            continue
        blocked = blocked_roads_at(specs, start)
        for entrance in network["entrances"]:
            if bfs_path(network, blocked, entrance, network["external"]) is None:
                return {
                    "entrance": entrance,
                    "start": start,
                    "end": end,
                    "blocked_roads": sorted(blocked),
                    "external_point": network["external"],
                }
    return None


# ---------- 批量选时（字典序最优组合） ----------

def solve_batch(
    network: dict[str, Any],
    applications: list[dict[str, Any]],
    fixed_specs: list[dict[str, Any]],
) -> list[int] | None:
    """按申请顺序逐项比较备选时段的位置，返回字典序最靠前的可行组合。

    每条申请选择一个完整时段并占用其全部道路。约束：
      1. 与固定占道（有效通告、已签发许可）及其他已选申请在**同一道路**
         上的时段不重叠；
      2. 与固定占道及已选申请一起，全天每个出入口可达外部接入点。

    深度优先按申请顺序、时段偏好顺序展开。占道只增不减，所以部分组合的
    冲突或断连都无法由后续申请修复，可安全剪枝；第一个完整解即按申请
    顺序与时段时间位置比较后最靠前的组合。
    """
    assignment: list[int | None] = [None] * len(applications)
    specs_so_far: list[dict[str, Any]] = list(fixed_specs)

    def candidate_spec(app: dict[str, Any], rank: int) -> dict[str, Any]:
        return {
            "label": f"application[{app['index']}]",
            "roads": list(app["roads"]),
            "intervals": [app["windows"][rank]],
        }

    def dfs(i: int) -> bool:
        if i == len(applications):
            return True
        app = applications[i]
        for rank, _window in enumerate(app["windows"]):
            spec = candidate_spec(app, rank)
            if find_conflicts(spec, specs_so_far, limit=1):
                continue
            trial = specs_so_far + [spec]
            if connectivity_failure(network, trial) is not None:
                continue
            assignment[i] = rank
            specs_so_far.append(spec)
            if dfs(i + 1):
                return True
            specs_so_far.pop()
            assignment[i] = None
        return False

    if not dfs(0):
        return None
    return [int(rank) for rank in assignment]  # type: ignore[arg-type]


def describe_no_solution(
    network: dict[str, Any],
    applications: list[dict[str, Any]],
    fixed_specs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """为整批不可行生成逐项诊断（仅用于错误响应，不改变判定结果）。"""
    diagnostics: list[dict[str, Any]] = []
    for app in applications:
        reasons = []
        for rank, window in enumerate(app["windows"]):
            spec = {
                "label": f"application[{app['index']}]",
                "roads": list(app["roads"]),
                "intervals": [window],
            }
            conflicts = find_conflicts(spec, fixed_specs, limit=2)
            failure = connectivity_failure(network, fixed_specs + [spec])
            reasons.append(
                {
                    "window_index": rank,
                    "window": window,
                    "conflicts_with_existing": conflicts,
                    "connectivity_failure": failure,
                }
            )
        diagnostics.append(
            {
                "application_index": app["index"],
                "term_id": app["term_id"],
                "roads": app["roads"],
                "windows": reasons,
            }
        )
    return diagnostics
