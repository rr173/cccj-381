"""协作改稿与试织发布业务：图样版本、离线改稿批次合并、模拟试织、发布冻结。

领域事实（与任务书逐条对应）：

* 图样（draft）只保存「行 + [区域, 颜色]」格式的版本序列；初稿用既有
  ``model.parse_pattern`` 同一套格式校验。每个版本的每一行都有**跨版本稳定
  的行身份 row_id**：行被别人移动后身份不变，改色/插入/移动都按身份跟随。
* 一次交回是一个批次 ``operations``，并注明编辑时看到的 ``base_version``。
  行号、插入位置、移动定位行全部是**基准版本坐标、从零开始**；批次内按给出
  的顺序应用，但所有定位先解析成基准版本的行身份，不随本批前面操作造成的
  行号变化而偏移；本批新插入的行没有基准身份，批内不可被引用。
* 合并规则（基准版本 B -> 当前版本 C 之间已有别人交稿）：
  - 改色跟随目标行身份：该行即使被别人显式移动过，改色仍落在它上面；
  - 插入/移动的定位行按身份跟随，定位行仍存在即可合并，被删则冲突；
  - 目标行已被删除时，即使有人插回内容完全相同的新行，写给旧身份的操作
    一律拒绝（身份而非内容）；
  - 同一色格（行身份 + 区域）在 B 之后被改过色：仅当本次要写的颜色与
    **当前色**相同才可合并（收敛），否则冲突；
  - 删除的行在 B 之后被改过色或被显式移动过 -> 冲突；
  - 移动的源行在 B 之后已被显式移动过 -> 冲突。
* 冲突一次性收集本批全部问题，每条指出操作序号、原始操作与原稿位置；
  任何冲突都使整批不生效（先在副本上计算，提交前不落任何状态）。
* 试织（trial）针对「指定草稿版本 + 夹具 + 拍数上限」调用现有求解器，
  成功/阻塞都落记录。只有**仍为当前版本**的成功试织可发布；稿子一旦产生
  新版本，即使内容一模一样，旧试织也过期，必须对新版本重新试织。
* 发布（publication）冻结试织时的图样、夹具、拍数上限与试织记录；
  之后草稿/发布的任何改动都不影响发布快照。``POST /sessions`` 支持
  ``publish_id`` 凭发布编号开机，使用冻结参数；直接提交 fixture/pattern
  开会话的旧用法保持不变。
* 全部业务原子落盘 ``<data-dir>/draft_state.json``，重启后可继续交回旧稿、
  查询版本/试织/发布记录并凭旧发布开机。
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .model import LoomError, parse_fixture, parse_pattern
from .solver import solve


# ---------------------------------------------------------------- 错误与 ID


class DraftError(Exception):
    """协作改稿/试织发布的可预期错误；``status`` 决定 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 400,
                 conflicts: Optional[List[dict]] = None):
        super().__init__(message)
        self.status = status
        self.conflicts: List[dict] = conflicts or []


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


def _new_row_id() -> str:
    return f"ROW-{uuid.uuid4().hex[:12].upper()}"


def _now() -> float:
    return time.time()


# 操作类型
OP_RECOLOR = "recolor"
OP_DELETE = "delete"
OP_INSERT = "insert"
OP_MOVE = "move"
_OP_TYPES = {OP_RECOLOR, OP_DELETE, OP_INSERT, OP_MOVE}

# 冲突代码（同时作为 HTTP 409 响应 conflicts[].code 的稳定取值）
C_BASE_VERSION = "base_version_not_found"
C_BASE_ROW_RANGE = "base_row_out_of_range"
C_BASE_POS_RANGE = "base_position_out_of_range"
C_BASE_ZONE_MISSING = "zone_not_in_base_row"
C_TARGET_DELETED = "target_row_deleted"
C_ANCHOR_DELETED = "anchor_row_deleted"
C_CONCURRENT_RECOLOR = "concurrent_recolor"
C_DELETE_RECOLORED = "delete_row_recolored"
C_DELETE_MOVED = "delete_row_moved"
C_MOVE_ALREADY_MOVED = "move_row_already_moved"
C_BATCH_SEQUENCE = "batch_sequence_conflict"


# ---------------------------------------------------------------- 数据模型


@dataclass
class DraftVersionRecord:
    version: int
    created_at: float
    kind: str                         # initial / revision
    pattern: List[List[List[Any]]]    # 既有格式：行 -> [[区域, 颜色], ...]
    row_ids: List[str]                 # 与 pattern 行平行的稳定行身份
    base_version: Optional[int] = None
    operations: List[dict] = field(default_factory=list)   # 客户原始批次
    resolution: List[dict] = field(default_factory=list)   # 逐操作解析结果
    changes: List[dict] = field(default_factory=list)       # 本版落账事件


@dataclass
class TrialRecord:
    trial_id: str
    draft_id: str
    version: int                       # 试织时的草稿版本
    fixture: dict                      # 提交时的夹具原样快照
    horizon: Optional[int]            # 拍数上限（None=求解器默认）
    status: str                        # success / blocked
    result: dict                       # SolveResult.to_json()
    created_at: float
    publish_id: Optional[str] = None


@dataclass
class Publication:
    publish_id: str
    draft_id: str
    version: int                       # 发布对应的草稿版本
    trial_id: str
    pattern: List[List[List[Any]]]     # 冻结图样
    fixture: dict                      # 冻结夹具
    horizon: Optional[int]            # 冻结拍数上限
    created_at: float


@dataclass
class PatternDraft:
    draft_id: str
    created_at: float
    versions: List[DraftVersionRecord] = field(default_factory=list)
    trials: Dict[str, TrialRecord] = field(default_factory=dict)
    publications: Dict[str, Publication] = field(default_factory=dict)


# ---------------------------------------------------------------- 批次解析


def _as_index(value: Any, field_name: str, op_index: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DraftError(
            f"第 {op_index} 个操作的 {field_name} 必须是非负整数"
            "（行号以基准版本为准、从零开始）", status=400)
    if value < 0:
        raise DraftError(
            f"第 {op_index} 个操作的 {field_name} 不能为负: {value}",
            status=400)
    return value


def _normalize_op(op: Any, op_index: int) -> dict:
    """把客户操作归一化为内部结构；形状错误直接 400。"""
    if not isinstance(op, dict):
        raise DraftError(f"第 {op_index} 个操作必须是对象: {op!r}", 400)
    kind = op.get("op", op.get("type"))
    if kind is None:
        raise DraftError(
            f"第 {op_index} 个操作缺少 op 字段"
            f"（支持 {sorted(_OP_TYPES)}）", 400)
    kind = str(kind)
    if kind not in _OP_TYPES:
        raise DraftError(
            f"第 {op_index} 个操作类型未知: {kind!r}；"
            f"支持 {sorted(_OP_TYPES)}", 400)
    norm: Dict[str, Any] = {"kind": kind, "index": op_index, "raw": op}

    if kind in (OP_RECOLOR, OP_DELETE, OP_MOVE):
        norm["row"] = _as_index(op.get("row"), "row", op_index)

    if kind == OP_RECOLOR:
        if "zone" not in op:
            raise DraftError(f"第 {op_index} 个 recolor 操作缺少 zone", 400)
        norm["zone"] = _as_index(op["zone"], "zone", op_index)
        color = op.get("color")
        if not isinstance(color, str) or not color:
            raise DraftError(
                f"第 {op_index} 个 recolor 操作的 color 必须是非空字符串", 400)
        norm["color"] = color

    if kind == OP_INSERT:
        norm["position"] = _as_index(op.get("position"), "position", op_index)
        row_data = op.get("row")
        if not isinstance(row_data, list):
            raise DraftError(
                f"第 {op_index} 个 insert 操作的 row 必须是"
                " [[区域, 颜色], ...] 数组", 400)
        try:
            parsed = parse_pattern([row_data])
        except LoomError as exc:
            raise DraftError(
                f"第 {op_index} 个 insert 行不符合图样格式: {exc}", 400)
        norm["cells"] = [[int(z), str(c)] for z, c in parsed[0]]

    if kind == OP_MOVE:
        norm["before"] = _as_index(op.get("before"), "before", op_index)

    return norm


# ---------------------------------------------------------------- 合并引擎


def _cell_color(row_cells: List[List[Any]], zone: int) -> Optional[str]:
    for z, color in row_cells:
        if int(z) == zone:
            return str(color)
    return None


def _conflict(code: str, op: dict, *, message: str,
              location: dict, row_id: Optional[str] = None,
              detail: Optional[dict] = None) -> dict:
    entry: Dict[str, Any] = {
        "code": code,
        "op_index": op["index"],
        "op": op["raw"],
        "message": message,
        "base_location": location,
    }
    if row_id is not None:
        entry["row_id"] = row_id
    if detail:
        entry["detail"] = detail
    return entry


def _history_flags(draft: PatternDraft, base_version: int
                   ) -> Tuple[set, set, Dict[str, List[int]]]:
    """扫描基准之后已提交版本的落账事件。

    返回 (被显式移动过的行身份集合, 被改过色的 (行身份, 区域) 集合,
    行身份 -> 发生显式移动的版本号列表)。
    """
    moved: set = set()
    recolored: set = set()
    move_versions: Dict[str, List[int]] = {}
    for rec in draft.versions:
        if rec.version <= base_version:
            continue
        for ch in rec.changes:
            if ch.get("kind") == OP_MOVE and ch.get("moved", True):
                rid = ch["row_id"]
                moved.add(rid)
                move_versions.setdefault(rid, []).append(rec.version)
            elif ch.get("kind") == OP_RECOLOR:
                recolored.add((ch["row_id"], int(ch["zone"])))
    return moved, recolored, move_versions


def _validate_base_refs(base: DraftVersionRecord, ops: List[dict]) -> None:
    """所有行号/定位行必须在基准版本坐标内（零起；插入/移动允许等于行数=末尾）。"""
    n = len(base.row_ids)
    for op in ops:
        i = op["index"]
        kind = op["kind"]
        if kind in (OP_RECOLOR, OP_DELETE, OP_MOVE):
            if op["row"] >= n:
                raise DraftError(
                    f"第 {i} 个操作引用的基准行号 row={op['row']} 超出"
                    f"基准版本 v{base.version} 的行范围 0..{n - 1}", 400)
        if kind == OP_RECOLOR:
            zone = op["zone"]
            if _cell_color(base.pattern[op["row"]], zone) is None:
                raise DraftError(
                    f"第 {i} 个 recolor 操作的区域 {zone} 不在基准版本"
                    f"第 {op['row']} 行 {base.pattern[op['row']]} 中"
                    "（改色只能针对该行已有区域）", 400)
        if kind == OP_INSERT and op["position"] > n:
            raise DraftError(
                f"第 {i} 个 insert 的定位行 position={op['position']} 超出"
                f"基准版本 v{base.version} 的定位范围 0..{n}"
                "（position=行数 表示追加到末尾）", 400)
        if kind == OP_MOVE and op["before"] > n:
            raise DraftError(
                f"第 {i} 个 move 的定位行 before={op['before']} 超出"
                f"基准版本 v{base.version} 的行范围 0..{n - 1}；"
                f"before={n} 可表示移到末尾", 400)


def _collect_conflicts(draft: PatternDraft, base: DraftVersionRecord,
                       current: DraftVersionRecord,
                       ops: List[dict]) -> List[dict]:
    """对照「基准 -> 当前」的已提交变化，收集整批全部合并冲突。"""
    base_ids = base.row_ids
    cur_cells: Dict[str, List[List[Any]]] = {
        rid: [list(cell) for cell in row]
        for rid, row in zip(current.row_ids, current.pattern)}
    moved_since, recolored_cells, move_versions = _history_flags(
        draft, base.version)

    conflicts: List[dict] = []
    for op in ops:
        i = op["index"]
        kind = op["kind"]

        if kind == OP_RECOLOR:
            rid = base_ids[op["row"]]
            loc = {"kind": "target_row", "row": op["row"], "zone": op["zone"]}
            if rid not in cur_cells:
                conflicts.append(_conflict(
                    C_TARGET_DELETED, op,
                    message=f"第 {i} 个改色操作指向基准第 {op['row']} 行"
                            f"（行身份 {rid}），该行在基准版本之后已被删除；"
                            "即使有人插回内容相同的行，也不是同一行身份",
                    location=loc, row_id=rid,
                    detail={"base_row_content": base.pattern[op["row"]]}))
                continue
            zone = op["zone"]
            cur_color = _cell_color(cur_cells[rid], zone)
            base_color = _cell_color(base.pattern[op["row"]], zone)
            if cur_color != base_color:
                # 同一色格在基准之后被改过色：仅当本次颜色 == 现色才可合并。
                if op["color"] == cur_color:
                    op["_converged"] = True
                else:
                    conflicts.append(_conflict(
                        C_CONCURRENT_RECOLOR, op,
                        message=f"第 {i} 个改色操作与他人的改色冲突：基准颜色 "
                                f"{base_color!r}，当前颜色 {cur_color!r}，"
                                f"本批要写 {op['color']!r}；"
                                "只有本批颜色与当前颜色相同才可合并",
                        location=loc, row_id=rid,
                        detail={"base_color": base_color,
                                "current_color": cur_color,
                                "requested_color": op["color"],
                                "recolor_events": [
                                    e for e in _recolor_events(draft, base.version,
                                                               rid, zone)]}))

        elif kind == OP_DELETE:
            rid = base_ids[op["row"]]
            loc = {"kind": "target_row", "row": op["row"]}
            if rid not in cur_cells:
                conflicts.append(_conflict(
                    C_TARGET_DELETED, op,
                    message=f"第 {i} 个删除操作指向基准第 {op['row']} 行"
                            f"（行身份 {rid}），该行已被基准之后的交稿删除",
                    location=loc, row_id=rid,
                    detail={"base_row_content": base.pattern[op["row"]]}))
                continue
            if rid in moved_since:
                conflicts.append(_conflict(
                    C_DELETE_MOVED, op,
                    message=f"第 {i} 个删除操作要删的基准第 {op['row']} 行"
                            f"（行身份 {rid}）在基准版本之后被显式移动过"
                            f"（版本 {move_versions.get(rid)}），结构性意图冲突",
                    location=loc, row_id=rid,
                    detail={"explicit_move_versions": move_versions.get(rid)}))
            changed = []
            for z, base_color in base.pattern[op["row"]]:
                cur_color = _cell_color(cur_cells[rid], int(z))
                if cur_color != base_color:
                    changed.append({"zone": int(z), "base_color": base_color,
                                    "current_color": cur_color})
            if changed:
                conflicts.append(_conflict(
                    C_DELETE_RECOLORED, op,
                    message=f"第 {i} 个删除操作要删的基准第 {op['row']} 行"
                            f"（行身份 {rid}）在基准版本之后被改过色：{changed}；"
                            "删除会丢掉他人的改色，整批拒绝",
                    location=loc, row_id=rid, detail={"changed_cells": changed}))

        elif kind == OP_INSERT:
            p = op["position"]
            if p < len(base_ids):
                anchor = base_ids[p]
                loc = {"kind": "anchor", "position": p,
                       "anchor_row": p}
                if anchor not in cur_cells:
                    conflicts.append(_conflict(
                        C_ANCHOR_DELETED, op,
                        message=f"第 {i} 个插入操作的定位行是基准第 {p} 行"
                                f"（行身份 {anchor}），该行在基准之后已被删除，"
                                "插入无法跟随仍存在的定位行",
                        location=loc, row_id=anchor))
            else:
                loc = {"kind": "end", "position": p}

        elif kind == OP_MOVE:
            rid = base_ids[op["row"]]
            anchor = (base_ids[op["before"]]
                      if op["before"] < len(base_ids) else None)
            loc = {"kind": "move", "row": op["row"], "before": op["before"]}
            if rid not in cur_cells:
                conflicts.append(_conflict(
                    C_TARGET_DELETED, op,
                    message=f"第 {i} 个移动操作的源行是基准第 {op['row']} 行"
                            f"（行身份 {rid}），该行已被基准之后的交稿删除",
                    location=loc, row_id=rid))
            elif rid in moved_since:
                conflicts.append(_conflict(
                    C_MOVE_ALREADY_MOVED, op,
                    message=f"第 {i} 个移动操作要移动的基准第 {op['row']} 行"
                            f"（行身份 {rid}）在基准版本之后已被显式移动过"
                            f"（版本 {move_versions.get(rid)}），移动冲突",
                    location=loc, row_id=rid,
                    detail={"explicit_move_versions": move_versions.get(rid)}))
            if anchor is not None and anchor not in cur_cells:
                conflicts.append(_conflict(
                    C_ANCHOR_DELETED, op,
                    message=f"第 {i} 个移动操作的定位行是基准第 {op['before']} 行"
                            f"（行身份 {anchor}），该行在基准之后已被删除",
                    location=loc, row_id=anchor))

    return conflicts


def _recolor_events(draft: PatternDraft, base_version: int,
                    rid: str, zone: int) -> List[dict]:
    out = []
    for rec in draft.versions:
        if rec.version <= base_version:
            continue
        for ch in rec.changes:
            if (ch.get("kind") == OP_RECOLOR and ch.get("row_id") == rid
                    and int(ch.get("zone", -1)) == zone):
                out.append({"version": rec.version, "old_color": ch.get("old_color"),
                            "new_color": ch.get("new_color")})
    return out


def _apply_batch(current: DraftVersionRecord, ops: List[dict]
                  ) -> Tuple[List[List[List[Any]]], List[str], List[dict], List[dict]]:
    """在当前版本的副本上按批内顺序应用操作。

    所有定位都已在冲突阶段解析为行身份；这里只做身份级顺序变换。
    返回 (新图样, 新行身份顺序, 逐操作 resolution, 新版本 changes 事件)。
    任何批内自相矛盾（如先删后引）抛 DraftError(409 + conflicts)。
    """
    order: List[str] = list(current.row_ids)
    rows: Dict[str, List[List[Any]]] = {
        rid: [list(cell) for cell in row]
        for rid, row in zip(current.row_ids, current.pattern)}

    resolution: List[dict] = []
    changes: List[dict] = []
    intra_conflicts: List[dict] = []

    def fail(op: dict, code: str, message: str, location: dict,
             row_id: Optional[str] = None) -> None:
        intra_conflicts.append(_conflict(
            code, op, message=message, location=location, row_id=row_id))

    for op in ops:
        i = op["index"]
        kind = op["kind"]

        if kind == OP_RECOLOR:
            rid = op["_row_id"]
            loc = {"kind": "target_row", "row": op["row"], "zone": op["zone"]}
            if rid not in rows:
                fail(op, C_BATCH_SEQUENCE,
                     f"第 {i} 个改色操作的目标行 {rid} 已被本批更早的操作删除",
                     loc, rid)
                continue
            zone = op["zone"]
            old_color = _cell_color(rows[rid], zone)
            for cell in rows[rid]:
                if int(cell[0]) == zone:
                    cell[1] = op["color"]
                    break
            changes.append({"kind": OP_RECOLOR, "row_id": rid, "zone": zone,
                            "old_color": old_color, "new_color": op["color"],
                            "op_index": i})
            resolution.append({"op_index": i, "op": OP_RECOLOR,
                               "row_id": rid, "applied": True,
                               "old_color": old_color, "new_color": op["color"],
                               "converged": bool(op.get("_converged"))})

        elif kind == OP_DELETE:
            rid = op["_row_id"]
            loc = {"kind": "target_row", "row": op["row"]}
            if rid not in order:
                fail(op, C_BATCH_SEQUENCE,
                     f"第 {i} 个删除操作的目标行 {rid} 已被本批更早的操作删除",
                     loc, rid)
                continue
            order.remove(rid)
            rows.pop(rid, None)
            changes.append({"kind": OP_DELETE, "row_id": rid, "op_index": i})
            resolution.append({"op_index": i, "op": OP_DELETE,
                               "row_id": rid, "applied": True})

        elif kind == OP_INSERT:
            anchor = op.get("_anchor_id")  # None 表示追加末尾
            new_id = _new_row_id()
            rows[new_id] = [list(c) for c in op["cells"]]
            loc = {"kind": "anchor", "position": op["position"]}
            if anchor is None:
                order.append(new_id)
                at = len(order) - 1
            else:
                if anchor not in order:
                    fail(op, C_BATCH_SEQUENCE,
                         f"第 {i} 个插入操作的定位行 {anchor} 已被本批更早的操作删除",
                         loc, anchor)
                    # 回滚本行新身份（尚未进入 order 的情况除外）
                    rows.pop(new_id, None)
                    continue
                at = order.index(anchor)
                order.insert(at, new_id)
            changes.append({"kind": OP_INSERT, "row_id": new_id,
                            "anchor_row_id": anchor, "op_index": i})
            resolution.append({"op_index": i, "op": OP_INSERT,
                               "row_id": new_id, "anchor_row_id": anchor,
                               "applied": True, "result_position": at})

        elif kind == OP_MOVE:
            rid = op["_row_id"]
            anchor = op.get("_anchor_id")
            loc = {"kind": "move", "row": op["row"], "before": op["before"]}
            if rid == anchor:
                # 移到自身之前：空操作，行保持不动，不产生移动事件。
                resolution.append({"op_index": i, "op": OP_MOVE,
                                   "row_id": rid, "anchor_row_id": anchor,
                                   "applied": True, "no_op": True})
                continue
            if rid not in order:
                fail(op, C_BATCH_SEQUENCE,
                     f"第 {i} 个移动操作的源行 {rid} 已被本批更早的操作删除",
                     loc, rid)
                continue
            order.remove(rid)
            if anchor is None:
                order.append(rid)
                at = len(order) - 1
            else:
                if anchor not in order:
                    fail(op, C_BATCH_SEQUENCE,
                         f"第 {i} 个移动操作的定位行 {anchor} 已被本批更早的操作删除",
                         loc, anchor)
                    # 源行已从 order 移除，放回末尾以保持副本一致（本批最终会整体拒绝）
                    order.append(rid)
                    continue
                at = order.index(anchor)
                order.insert(at, rid)
            changes.append({"kind": OP_MOVE, "row_id": rid,
                            "anchor_row_id": anchor, "op_index": i,
                            "moved": True})
            resolution.append({"op_index": i, "op": OP_MOVE,
                               "row_id": rid, "anchor_row_id": anchor,
                               "applied": True, "result_position": at})

    if intra_conflicts:
        raise DraftError(
            f"批次内顺序导致 {len(intra_conflicts)} 处无法应用，整批未生效",
            status=409, conflicts=intra_conflicts)

    new_pattern = [[list(cell) for cell in rows[rid]] for rid in order]
    return new_pattern, list(order), resolution, changes


# ---------------------------------------------------------------- 服务


class DraftService:
    """图样版本 / 改稿批次 / 试织 / 发布状态机；方法在同一把 RLock 下串行落盘。"""

    def __init__(self, data_dir: Optional[str] = None) -> None:
        self._lock = threading.RLock()
        self.data_dir = data_dir
        self.state_path: Optional[str] = None
        self.drafts: Dict[str, PatternDraft] = {}
        self.trials: Dict[str, TrialRecord] = {}
        self.publications: Dict[str, Publication] = {}
        if data_dir:
            os.makedirs(data_dir, exist_ok=True)
            self.state_path = os.path.join(data_dir, "draft_state.json")
            self._load_locked()

    # ------------------------------------------------------------ 持久化

    def _dump_locked(self) -> dict:
        return {
            "format": "weaving-draft-state",
            "version": 1,
            "saved_at": _now(),
            "drafts": [
                {
                    "draft_id": d.draft_id,
                    "created_at": d.created_at,
                    "versions": [vars(v) for v in d.versions],
                    "trials": [vars(t) for t in d.trials.values()],
                    "publications": [vars(p) for p in d.publications.values()],
                }
                for d in self.drafts.values()
            ],
        }

    def _save_locked(self) -> None:
        if not self.state_path:
            return
        payload = json.dumps(self._dump_locked(), ensure_ascii=False,
                             indent=2).encode("utf-8")
        tmp = self.state_path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.state_path)

    def _load_locked(self) -> None:
        assert self.state_path is not None
        if not os.path.exists(self.state_path):
            return
        with open(self.state_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        for dd in data.get("drafts", []):
            versions = [DraftVersionRecord(**vd)
                        for vd in dd.get("versions", [])]
            draft = PatternDraft(draft_id=dd["draft_id"],
                                 created_at=dd.get("created_at", _now()),
                                 versions=versions)
            for td in dd.get("trials", []):
                trial = TrialRecord(**td)
                draft.trials[trial.trial_id] = trial
                self.trials[trial.trial_id] = trial
            for pd in dd.get("publications", []):
                pub = Publication(**pd)
                draft.publications[pub.publish_id] = pub
                self.publications[pub.publish_id] = pub
            self.drafts[draft.draft_id] = draft

    # ------------------------------------------------------------ 视图

    @staticmethod
    def version_view(draft_id: str, rec: DraftVersionRecord) -> dict:
        return {
            "draft_id": draft_id,
            "version": rec.version,
            "kind": rec.kind,
            "created_at": rec.created_at,
            "base_version": rec.base_version,
            "pattern": rec.pattern,
            "row_ids": rec.row_ids,
            "operations": rec.operations,
            "resolution": rec.resolution,
            "changes": rec.changes,
        }

    @staticmethod
    def trial_view(t: TrialRecord) -> dict:
        return {
            "trial_id": t.trial_id,
            "draft_id": t.draft_id,
            "version": t.version,
            "horizon": t.horizon,
            "status": t.status,
            "result": t.result,
            "created_at": t.created_at,
            "publish_id": t.publish_id,
            "fixture": t.fixture,
        }

    @staticmethod
    def publication_view(p: Publication) -> dict:
        return {
            "publish_id": p.publish_id,
            "draft_id": p.draft_id,
            "version": p.version,
            "trial_id": p.trial_id,
            "pattern": p.pattern,
            "fixture": p.fixture,
            "horizon": p.horizon,
            "created_at": p.created_at,
        }

    def _summary_locked(self, d: PatternDraft) -> dict:
        cur = d.versions[-1]
        return {
            "draft_id": d.draft_id,
            "created_at": d.created_at,
            "current_version": cur.version,
            "version_count": len(d.versions),
            "current_rows": len(cur.pattern),
            "trial_count": len(d.trials),
            "publication_count": len(d.publications),
        }

    def draft_detail(self, draft_id: str) -> dict:
        with self._lock:
            d = self.get_draft(draft_id)
            cur = d.versions[-1]
            return {
                **self._summary_locked(d),
                "current": self.version_view(d.draft_id, cur),
                "versions": [
                    {"version": v.version, "kind": v.kind,
                     "created_at": v.created_at, "base_version": v.base_version,
                     "operation_count": len(v.operations)}
                    for v in d.versions],
                "trials": [self.trial_view(t)
                           for t in sorted(d.trials.values(),
                                           key=lambda x: x.created_at)],
                "publications": [self.publication_view(p)
                                 for p in sorted(d.publications.values(),
                                                 key=lambda x: x.created_at)],
            }

    def list_drafts(self) -> List[dict]:
        with self._lock:
            return [self._summary_locked(d)
                    for d in sorted(self.drafts.values(),
                                    key=lambda x: x.created_at)]

    def get_draft(self, draft_id: str) -> PatternDraft:
        d = self.drafts.get(str(draft_id))
        if d is None:
            raise DraftError(f"图样不存在: {draft_id}", status=404)
        return d

    def get_version(self, draft_id: str, version: int) -> DraftVersionRecord:
        with self._lock:
            d = self.get_draft(draft_id)
            if isinstance(version, bool) or not isinstance(version, int):
                raise DraftError("版本号必须是整数", 400)
            for rec in d.versions:
                if rec.version == version:
                    return rec
            raise DraftError(
                f"图样 {draft_id} 不存在版本 v{version}"
                f"（当前 v{d.versions[-1].version}）", status=404)

    def version_detail(self, draft_id: str, version: int) -> dict:
        with self._lock:
            d = self.get_draft(draft_id)
            rec = self.get_version(draft_id, version)  # 已在锁内可重入
            return self.version_view(d.draft_id, rec)

    def get_trial(self, trial_id: str) -> TrialRecord:
        t = self.trials.get(str(trial_id))
        if t is None:
            raise DraftError(f"试织记录不存在: {trial_id}", status=404)
        return t

    def trial_detail(self, trial_id: str) -> dict:
        with self._lock:
            return self.trial_view(self.get_trial(trial_id))

    def list_publications(self) -> List[dict]:
        with self._lock:
            return [self.publication_view(p)
                    for p in sorted(self.publications.values(),
                                    key=lambda p: p.created_at)]

    def get_publication(self, publish_id: str) -> Publication:
        p = self.publications.get(str(publish_id))
        if p is None:
            raise DraftError(f"发布编号不存在: {publish_id}", status=404)
        return p

    def publication_detail(self, publish_id: str) -> dict:
        with self._lock:
            return self.publication_view(self.get_publication(publish_id))

    # ------------------------------------------------------------ 建初稿

    def create_draft(self, pattern_data: Any,
                     draft_id: Optional[str] = None) -> dict:
        with self._lock:
            did = str(draft_id) if draft_id is not None else _new_id("PAT")
            if did in self.drafts:
                raise DraftError(f"图样 ID 已存在: {did}", status=409)
            try:
                rows = parse_pattern(pattern_data)
            except LoomError as exc:
                raise DraftError(f"初稿图样格式不合法: {exc}", status=400)
            row_ids = [_new_row_id() for _ in rows]
            pattern_json = [[[int(z), str(c)] for z, c in row] for row in rows]
            rec = DraftVersionRecord(
                version=1, created_at=_now(), kind="initial",
                pattern=pattern_json, row_ids=row_ids)
            draft = PatternDraft(draft_id=did, created_at=rec.created_at,
                                 versions=[rec])
            self.drafts[did] = draft
            self._save_locked()
            return self.draft_detail(did)

    # ------------------------------------------------------------ 交回批次

    def submit_revision(self, draft_id: str,
                        base_version: Any,
                        operations_data: Any) -> dict:
        with self._lock:
            d = self.get_draft(draft_id)
            if isinstance(base_version, bool) or not isinstance(base_version, int):
                raise DraftError(
                    "必须注明编辑时看到的草稿版本 base_version（整数版本号）",
                    status=400)
            base = None
            for rec in d.versions:
                if rec.version == base_version:
                    base = rec
                    break
            if base is None:
                raise DraftError(
                    f"基准版本不存在: v{base_version}（图样 {draft_id} "
                    f"当前为 v{d.versions[-1].version}）；旧稿可直接交回，"
                    "但 base_version 必须是该图样曾发布过的版本", status=400)
            if not isinstance(operations_data, list):
                raise DraftError("operations 必须是操作数组（一批修改）", 400)

            ops = [_normalize_op(op, i) for i, op in enumerate(operations_data)]
            _validate_base_refs(base, ops)

            current = d.versions[-1]
            conflicts = _collect_conflicts(d, base, current, ops)
            if conflicts:
                raise DraftError(
                    f"本批 {len(conflicts)} 处冲突：整批未生效，"
                    "请按 conflicts 中的操作序号与原稿位置修改后重交",
                    status=409, conflicts=conflicts)

            # 把基准行身份/定位身份挂到归一化操作上（引擎只认身份）。
            for op in ops:
                if op["kind"] in (OP_RECOLOR, OP_DELETE, OP_MOVE):
                    op["_row_id"] = base.row_ids[op["row"]]
                if op["kind"] == OP_INSERT:
                    p = op["position"]
                    op["_anchor_id"] = base.row_ids[p] if p < len(base.row_ids) else None
                if op["kind"] == OP_MOVE:
                    op["_anchor_id"] = (
                        base.row_ids[op["before"]]
                        if op["before"] < len(base.row_ids) else None)

            new_pattern, new_row_ids, resolution, changes = _apply_batch(
                current, ops)

            # 应用整批后的图样必须仍符合现有图样格式（同一套解析校验）。
            try:
                parse_pattern(new_pattern)
            except LoomError as exc:
                raise DraftError(
                    f"应用整批后的图样不符合现有图样格式，整批未生效: {exc}",
                    status=400)

            new_rec = DraftVersionRecord(
                version=current.version + 1, created_at=_now(),
                kind="revision", pattern=new_pattern, row_ids=new_row_ids,
                base_version=base.version, operations=list(operations_data),
                resolution=resolution, changes=changes)
            d.versions.append(new_rec)
            self._save_locked()

            converged_indexes = [r["op_index"] for r in resolution
                                if r.get("converged")]
            return {
                "draft_id": d.draft_id,
                "version": new_rec.version,
                "base_version": base.version,
                "previous_version": current.version,
                "created_at": new_rec.created_at,
                "applied_operations": len(ops),
                "converged_op_indexes": converged_indexes,
                "pattern": new_pattern,
                "row_ids": new_row_ids,
                "resolution": resolution,
                "changes": changes,
                "draft": self.draft_detail(d.draft_id),
            }

    # ------------------------------------------------------------ 模拟试织

    def record_trial(self, draft_id: str, payload: dict) -> dict:
        with self._lock:
            d = self.get_draft(draft_id)
            version = payload.get("version")
            if version is None:
                version = d.versions[-1].version
            if isinstance(version, bool) or not isinstance(version, int):
                raise DraftError("试织版本 version 必须是整数", 400)
            rec = next((v for v in d.versions if v.version == version), None)
            if rec is None:
                raise DraftError(
                    f"试织指定的草稿版本不存在: v{version}", status=404)

            fixture_data = payload.get("fixture")
            if not isinstance(fixture_data, dict):
                raise DraftError("试织必须提供 fixture 夹具对象", 400)
            try:
                fixture = parse_fixture(copy.deepcopy(fixture_data))
            except LoomError as exc:
                raise DraftError(f"夹具格式不合法: {exc}", status=400)
            try:
                pattern = parse_pattern(copy.deepcopy(rec.pattern))
            except LoomError as exc:
                raise DraftError(f"草稿版本图样格式不合法: {exc}", status=400)

            horizon = payload.get("horizon")
            if horizon is not None:
                if isinstance(horizon, bool) or not isinstance(horizon, int):
                    raise DraftError("horizon 拍数上限必须是正整数", 400)
                if horizon < 1:
                    raise DraftError("horizon 拍数上限必须 >= 1", 400)

            result = solve(fixture, pattern, horizon=horizon)
            tid = str(payload.get("trial_id") or _new_id("TRIAL"))
            if tid in self.trials:
                raise DraftError(f"试织记录 ID 已存在: {tid}", status=409)

            trial = TrialRecord(
                trial_id=tid, draft_id=d.draft_id, version=rec.version,
                fixture=copy.deepcopy(fixture_data), horizon=horizon,
                status="success" if result.feasible else "blocked",
                result=result.to_json(), created_at=_now())
            d.trials[tid] = trial
            self.trials[tid] = trial
            self._save_locked()
            return self.trial_view(trial)

    # ------------------------------------------------------------ 发布

    def publish(self, draft_id: str, payload: dict) -> dict:
        with self._lock:
            d = self.get_draft(draft_id)
            tid = payload.get("trial_id")
            if not tid:
                raise DraftError("发布必须指定成功的试织记录 trial_id", 400)
            trial = d.trials.get(str(tid)) or self.trials.get(str(tid))
            if trial is None or trial.draft_id != d.draft_id:
                raise DraftError(f"试织记录不存在或不属于图样 {draft_id}: {tid}",
                                 status=404)
            if trial.status != "success":
                raise DraftError(
                    f"试织 {trial.trial_id} 结果为 blocked（阻塞），"
                    "只有成功试织记录能用于发布", status=409)
            if trial.publish_id:
                raise DraftError(
                    f"试织 {trial.trial_id} 已发布为 {trial.publish_id}，"
                    "一条成功试织只能产生一个发布编号", status=409)
            current_version = d.versions[-1].version
            if trial.version != current_version:
                raise DraftError(
                    f"试织 {trial.trial_id} 基于草稿 v{trial.version}，"
                    f"当前草稿已是 v{current_version}；稿子改过后（即使内容"
                    "恢复成一模一样）也必须对新版本重新试织才能发布",
                    status=409,
                    conflicts=[{"code": "trial_version_expired",
                               "trial_id": trial.trial_id,
                               "trial_version": trial.version,
                               "current_version": current_version}])

            pid = str(payload.get("publish_id") or _new_id("PUB"))
            if pid in self.publications:
                raise DraftError(f"发布编号已存在: {pid}", status=409)

            rec = next(v for v in d.versions if v.version == trial.version)
            pub = Publication(
                publish_id=pid, draft_id=d.draft_id, version=trial.version,
                trial_id=trial.trial_id,
                pattern=copy.deepcopy(rec.pattern),
                fixture=copy.deepcopy(trial.fixture),
                horizon=trial.horizon, created_at=_now())
            d.publications[pid] = pub
            self.publications[pid] = pub
            trial.publish_id = pid
            self._save_locked()
            return self.publication_view(pub)
