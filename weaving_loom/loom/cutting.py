"""裁样业务：布卷登记、订单补排、裁切单、结果报告、疵区与持久化。

领域事实（与任务书逐条对应）：

* 登记布卷必须指定一个**已完成**的织机会话；格图每行是坐标行，每格填
  区域编号（对应会话 ``woven`` 的区域号）或 ``null``（无布）；每个已织
  区域在格图中恰好出现一次；布面颜色以会话确认的 ``woven[zone]`` 为准，
  登记后快照进布卷，布卷独立于织机会话保存。同一会话只能入库一卷。
* 订单按顺序列出样片：内芯是矩形颜色图，四周留边等宽 ``margin``，方向
  固定（不旋转）。内芯逐格比色；内芯+留边的整块裁切范围必须落在同一
  卷的已织格内，并避开疵点、已裁永久耗用区与所有订单的有效占用。
* 补排保留仍有效的占用与已满足样片，对其余样片求“能同时排下的最多份
  数”；数量并列时按订单顺序逐件比较落点，落点键为
  ``(布卷 ID, 左上角行, 左上角列)`` 升序，缺份为无穷大（排在任何落点
  之后）。
* 领单把一条补排占用换成带唯一编号的裁切单；报告 ``cut`` 永久耗用范围，
  报告 ``uncut`` 释放占用。相同编号相同结果重送返回原受理结果，矛盾结果
  拒绝。
* 疵区与未领单占用相交 -> 撤销该占用；与已领单/已裁范围相交 -> 裁出
  记录隔离，范围仍永久耗用，订单恢复缺份可补排。领单与报疵在同一把
  锁上串行，先受理者决定结局。
* 全部已受理业务原子落盘，服务重启后可查询、可继续办理。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

Rect = Tuple[int, int, int, int]  # r0, c0, r1, c1（含端点，零起）


class CutError(Exception):
    """裁样业务可预期错误；``status`` 决定 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


def _now() -> float:
    return time.time()


# ---------------------------------------------------------------- 数据模型


@dataclass
class Defect:
    defect_id: str
    roll_id: str
    r0: int
    c0: int
    r1: int
    c1: int
    reason: Optional[str]
    created_at: float


@dataclass
class Roll:
    roll_id: str
    session_id: str
    grid: List[List[Optional[int]]]
    colors: Dict[int, str]          # 区域编号 -> 会话确认布面颜色（快照）
    created_at: float

    @property
    def rows(self) -> int:
        return len(self.grid)

    @property
    def cols(self) -> int:
        return len(self.grid[0]) if self.grid else 0


@dataclass
class OrderItem:
    index: int
    name: Optional[str]
    pattern: List[List[str]]        # 内芯颜色图（方向固定）
    margin: int                     # 四周同宽留边格数
    state: str = "missing"          # missing / occupied / satisfied
    occupancy_id: Optional[str] = None
    satisfied_cut_id: Optional[str] = None
    last_ticket_id: Optional[str] = None
    last_reason: Optional[str] = None
    events: List[dict] = field(default_factory=list)


@dataclass
class Order:
    order_id: str
    items: List[OrderItem]
    created_at: float


@dataclass
class Occupancy:
    occupancy_id: str
    order_id: str
    item_index: int
    roll_id: str
    r0: int
    c0: int
    r1: int
    c1: int
    inner_r0: int
    inner_c0: int
    inner_r1: int
    inner_c1: int
    mask: int                       # 该卷格位位图（bit = r*W+c）
    status: str = "reserved"        # reserved/claimed/released/revoked/consumed
    ticket_id: Optional[str] = None
    created_at: float = field(default_factory=_now)
    note: Optional[str] = None


@dataclass
class Ticket:
    ticket_id: str
    occupancy_id: str
    order_id: str
    item_index: int
    roll_id: str
    r0: int
    c0: int
    r1: int
    c1: int
    status: str = "open"            # open / cut / uncut
    result: Optional[str] = None
    quarantined: bool = False
    defect_ids: List[str] = field(default_factory=list)
    created_at: float = field(default_factory=_now)
    closed_at: Optional[float] = None
    receipt: Optional[dict] = None


@dataclass
class CutRecord:
    cut_id: str
    ticket_id: str
    order_id: str
    item_index: int
    roll_id: str
    r0: int
    c0: int
    r1: int
    c1: int
    quarantined: bool = False
    defect_ids: List[str] = field(default_factory=list)
    created_at: float = field(default_factory=_now)


@dataclass
class Placement:
    roll_id: str
    r0: int
    c0: int
    r1: int
    c1: int
    mask: int

    @property
    def key(self) -> Tuple[str, int, int]:
        return (self.roll_id, self.r0, self.c0)

    def rect(self) -> Rect:
        return (self.r0, self.c0, self.r1, self.c1)


# ---------------------------------------------------------------- 几何工具


def rect_to_view(roll_id: str, rect: Rect) -> dict:
    r0, c0, r1, c1 = rect
    return {"roll_id": roll_id, "row0": r0, "col0": c0,
            "row1": r1, "col1": c1}


def rect_mask(roll: Roll, r0: int, c0: int, r1: int, c1: int) -> int:
    w = roll.cols
    mask = 0
    for r in range(r0, r1 + 1):
        base = r * w
        for c in range(c0, c1 + 1):
            mask |= 1 << (base + c)
    return mask


def rects_intersect(a: Rect, b: Rect) -> bool:
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def _as_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CutError(f"{field_name} 必须是整数")
    return value


def parse_rect_payload(data: dict, roll: Roll, *, prefix: str = "") -> Rect:
    try:
        r0 = _as_int(data["row0"], f"{prefix}row0")
        c0 = _as_int(data["col0"], f"{prefix}col0")
        r1 = _as_int(data["row1"], f"{prefix}row1")
        c1 = _as_int(data["col1"], f"{prefix}col1")
    except KeyError as exc:
        raise CutError(f"矩形缺少字段 {exc.args[0]}") from exc
    r0, r1 = sorted((r0, r1))
    c0, c1 = sorted((c0, c1))
    if r0 < 0 or c0 < 0 or r1 >= roll.rows or c1 >= roll.cols:
        raise CutError(
            f"矩形 {r0},{c0}..{r1},{c1} 超出布卷格图范围 "
            f"(rows={roll.rows}, cols={roll.cols})")
    return (r0, c0, r1, c1)


def parse_pattern(data: Any) -> List[List[str]]:
    if not isinstance(data, list) or not data:
        raise CutError("样片颜色图 pattern 必须是非空矩形数组")
    pattern: List[List[str]] = []
    width: Optional[int] = None
    for r, row in enumerate(data):
        if not isinstance(row, list) or not row:
            raise CutError(f"颜色图第 {r} 行必须是非空数组")
        parsed: List[str] = []
        for c, cell in enumerate(row):
            if not isinstance(cell, str) or not cell:
                raise CutError(f"颜色图第 {r} 行第 {c} 格颜色必须是非空字符串")
            parsed.append(cell)
        if width is None:
            width = len(parsed)
        elif len(parsed) != width:
            raise CutError("颜色图必须是矩形（每行宽度一致）")
        pattern.append(parsed)
    return pattern


# ---------------------------------------------------------------- 补排求解


def find_placements(roll: Roll, pattern: Sequence[Sequence[str]],
                    margin: int, blocked_mask: int) -> List[Placement]:
    """枚举一件样片在一卷布上的全部合法落点，按落点键升序。"""
    ph, pw = len(pattern), len(pattern[0])
    fh, fw = ph + 2 * margin, pw + 2 * margin
    if fh > roll.rows or fw > roll.cols:
        return []
    opts: List[Placement] = []
    grid = roll.grid
    colors = roll.colors
    for r in range(0, roll.rows - fh + 1):
        for c in range(0, roll.cols - fw + 1):
            mask = 0
            cloth_ok = True
            for rr in range(r, r + fh):
                row = grid[rr]
                base = rr * roll.cols
                for cc in range(c, c + fw):
                    zone = row[cc]
                    if zone is None:
                        cloth_ok = False
                        break
                    mask |= 1 << (base + cc)
                if not cloth_ok:
                    break
            if not cloth_ok or (mask & blocked_mask):
                continue
            # 内芯逐格比色（内芯相对整块左上角偏移 margin）
            color_ok = True
            for dr in range(ph):
                core_row = grid[r + margin + dr]
                want_row = pattern[dr]
                for dc in range(pw):
                    zone = core_row[c + margin + dc]
                    if colors.get(zone) != want_row[dc]:
                        color_ok = False
                        break
                if not color_ok:
                    break
            if color_ok:
                opts.append(Placement(
                    roll.roll_id, r, c, r + fh - 1, c + fw - 1, mask))
    opts.sort(key=lambda p: p.key)
    return opts


def pack_max_lex(options_by_item: Sequence[Sequence[Placement]],
                 initial_masks: Dict[str, int]
                 ) -> Tuple[int, List[Optional[Placement]]]:
    """最大份数 + 字典序最优落点。

    主目标：放置件数最多。并列时按样片顺序逐件比较落点键
    ``(roll_id, r, c)`` 升序，缺份（None）视为无穷大。

    返回 ``(最大份数 K, 每件决定的 Placement 或 None)``。
    """
    n = len(options_by_item)
    memo: Dict[Tuple[int, Tuple[Tuple[str, int], ...]], int] = {}

    def masks_key(masks: Dict[str, int]) -> Tuple[Tuple[str, int], ...]:
        return tuple(sorted(masks.items()))

    def max_from(i: int, masks: Dict[str, int]) -> int:
        if i == n:
            return 0
        key = (i, masks_key(masks))
        cached = memo.get(key)
        if cached is not None:
            return cached
        best = max_from(i + 1, masks)  # 本件缺份
        for p in options_by_item[i]:
            used = masks.get(p.roll_id, 0)
            if p.mask & used:
                continue
            nxt = dict(masks)
            nxt[p.roll_id] = used | p.mask
            best = max(best, 1 + max_from(i + 1, nxt))
        memo[key] = best
        return best

    k_max = max_from(0, dict(initial_masks))

    # 按订单顺序贪心构造字典序最小的 K 份方案：每件先试升序落点，
    # 选第一个仍能凑到 K 的落点；都不行才缺份（缺份键为无穷大）。
    masks = dict(initial_masks)
    decisions: List[Optional[Placement]] = []
    placed = 0
    for i in range(n):
        chosen: Optional[Placement] = None
        for p in options_by_item[i]:
            used = masks.get(p.roll_id, 0)
            if p.mask & used:
                continue
            nxt = dict(masks)
            nxt[p.roll_id] = used | p.mask
            if placed + 1 + max_from(i + 1, nxt) == k_max:
                chosen = p
                masks = nxt
                placed += 1
                break
        decisions.append(chosen)
    return k_max, decisions


# ---------------------------------------------------------------- 持久化


class CuttingService:
    """裁样业务状态机；所有公开方法在同一把 RLock 下串行并落盘。"""

    def __init__(self, data_dir: Optional[str] = None):
        self._lock = threading.RLock()
        self.data_dir = data_dir
        self.state_path: Optional[str] = None
        self.rolls: Dict[str, Roll] = {}
        self.orders: Dict[str, Order] = {}
        self.defects: Dict[str, Defect] = {}
        self.occupancies: Dict[str, Occupancy] = {}
        self.tickets: Dict[str, Ticket] = {}
        self.cuts: Dict[str, CutRecord] = {}
        if data_dir:
            os.makedirs(data_dir, exist_ok=True)
            self.state_path = os.path.join(data_dir, "cutting_state.json")
            self._load_locked()

    # ------------------------------------------------------------ 持久化

    def _dump_locked(self) -> dict:
        return {
            "version": 1,
            "saved_at": _now(),
            "rolls": [{
                "roll_id": r.roll_id,
                "session_id": r.session_id,
                "grid": r.grid,
                "colors": {str(z): c for z, c in r.colors.items()},
                "created_at": r.created_at,
            } for r in self.rolls.values()],
            "orders": [{
                "order_id": o.order_id,
                "created_at": o.created_at,
                "items": [vars(it) for it in o.items],
            } for o in self.orders.values()],
            "defects": [vars(d) for d in self.defects.values()],
            "occupancies": [vars(o) for o in self.occupancies.values()],
            "tickets": [vars(t) for t in self.tickets.values()],
            "cuts": [vars(c) for c in self.cuts.values()],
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
        for rd in data.get("rolls", []):
            colors = {int(z): c for z, c in rd.get("colors", {}).items()}
            self.rolls[rd["roll_id"]] = Roll(
                roll_id=rd["roll_id"], session_id=rd["session_id"],
                grid=rd["grid"], colors=colors, created_at=rd["created_at"])
        for od in data.get("orders", []):
            items = [OrderItem(**it) for it in od.get("items", [])]
            self.orders[od["order_id"]] = Order(
                order_id=od["order_id"], items=items,
                created_at=od["created_at"])
        for dd in data.get("defects", []):
            self.defects[dd["defect_id"]] = Defect(**dd)
        for od in data.get("occupancies", []):
            self.occupancies[od["occupancy_id"]] = Occupancy(**od)
        for td in data.get("tickets", []):
            self.tickets[td["ticket_id"]] = Ticket(**td)
        for cd in data.get("cuts", []):
            self.cuts[cd["cut_id"]] = CutRecord(**cd)

    # ------------------------------------------------------------ 查询视图

    def roll_view(self, roll: Roll) -> dict:
        defects = [self.defects[d] for d in sorted(self.defects)
                   if self.defects[d].roll_id == roll.roll_id]
        return {
            "roll_id": roll.roll_id,
            "session_id": roll.session_id,
            "rows": roll.rows,
            "cols": roll.cols,
            "grid": roll.grid,
            "colors": {str(z): c for z, c in sorted(roll.colors.items())},
            "woven_regions": sorted(roll.colors),
            "created_at": roll.created_at,
            "defects": [self.defect_view(d) for d in defects],
        }

    @staticmethod
    def defect_view(d: Defect) -> dict:
        return {"defect_id": d.defect_id, "roll_id": d.roll_id,
                "range": rect_to_view(d.roll_id, (d.r0, d.c0, d.r1, d.c1)),
                "reason": d.reason, "created_at": d.created_at}

    @staticmethod
    def ticket_view(t: Ticket) -> dict:
        return {
            "ticket_id": t.ticket_id,
            "occupancy_id": t.occupancy_id,
            "order_id": t.order_id,
            "item_index": t.item_index,
            "roll_id": t.roll_id,
            "range": rect_to_view(t.roll_id, (t.r0, t.c0, t.r1, t.c1)),
            "status": t.status,
            "result": t.result,
            "quarantined": t.quarantined,
            "defect_ids": list(t.defect_ids),
            "created_at": t.created_at,
            "closed_at": t.closed_at,
        }

    @staticmethod
    def cut_view(c: CutRecord) -> dict:
        return {
            "cut_id": c.cut_id,
            "ticket_id": c.ticket_id,
            "order_id": c.order_id,
            "item_index": c.item_index,
            "roll_id": c.roll_id,
            "range": rect_to_view(c.roll_id, (c.r0, c.c0, c.r1, c.c1)),
            "quarantined": c.quarantined,
            "defect_ids": list(c.defect_ids),
            "created_at": c.created_at,
        }

    def _item_view_locked(self, order: Order, item: OrderItem) -> dict:
        view: Dict[str, Any] = {
            "index": item.index,
            "name": item.name,
            "pattern": item.pattern,
            "margin": item.margin,
            "inner_rows": len(item.pattern),
            "inner_cols": len(item.pattern[0]),
            "cut_rows": len(item.pattern) + 2 * item.margin,
            "cut_cols": len(item.pattern[0]) + 2 * item.margin,
            "state": item.state,
            "range": None,
            "inner": None,
            "occupancy_id": item.occupancy_id,
            "ticket_id": item.last_ticket_id,
            "cut_id": item.satisfied_cut_id,
            "reason": item.last_reason,
        }
        if item.state == "satisfied" and item.satisfied_cut_id:
            cut = self.cuts.get(item.satisfied_cut_id)
            if cut is not None:
                view["range"] = rect_to_view(
                    cut.roll_id, (cut.r0, cut.c0, cut.r1, cut.c1))
                view["ticket_id"] = cut.ticket_id
                view["quarantined"] = cut.quarantined
            return view
        if item.state == "occupied" and item.occupancy_id:
            occ = self.occupancies.get(item.occupancy_id)
            if occ is not None:
                view["range"] = rect_to_view(
                    occ.roll_id, (occ.r0, occ.c0, occ.r1, occ.c1))
                view["inner"] = rect_to_view(
                    occ.roll_id,
                    (occ.inner_r0, occ.inner_c0, occ.inner_r1, occ.inner_c1))
                if occ.status == "claimed" and occ.ticket_id:
                    view["state"] = "claimed"
                    view["ticket_id"] = occ.ticket_id
                else:
                    view["state"] = "reserved"
                    view["ticket_id"] = None
        return view

    def order_view(self, order: Order) -> dict:
        tickets = [self.tickets[t] for t in sorted(self.tickets)
                   if self.tickets[t].order_id == order.order_id]
        cuts = [self.cuts[c] for c in sorted(self.cuts)
                if self.cuts[c].order_id == order.order_id]
        return {
            "order_id": order.order_id,
            "created_at": order.created_at,
            "items": [self._item_view_locked(order, it) for it in order.items],
            "tickets": [self.ticket_view(t) for t in tickets],
            "open_tickets": [t.ticket_id for t in tickets
                             if t.status == "open"],
            "quarantined_cuts": [self.cut_view(c) for c in cuts
                                 if c.quarantined],
            "satisfied_count": sum(1 for it in order.items
                                   if it.state == "satisfied"),
            "total_count": len(order.items),
        }

    # ------------------------------------------------------------ 登记布卷

    def register_roll(self, session: Any, grid: Any,
                      roll_id: Optional[str] = None) -> Roll:
        with self._lock:
            sid = getattr(session, "session_id", None)
            if not sid:
                raise CutError("登记布卷必须指定织机会话 session_id")
            if getattr(session, "status", None) != "completed":
                raise CutError(
                    f"织机会话 {sid} 状态为 {getattr(session, 'status', None)}"
                    "，只有已完成（completed）的会话才能登记布卷")
            if any(r.session_id == sid for r in self.rolls.values()):
                raise CutError(f"织机会话 {sid} 已入库一卷，同一会话只能登记一卷",
                               status=409)
            rid = str(roll_id) if roll_id else _new_id("ROLL")
            if rid in self.rolls:
                raise CutError(f"布卷 ID 已存在: {rid}", status=409)

            if not isinstance(grid, list) or not grid or not all(
                    isinstance(row, list) for row in grid):
                raise CutError("格图 grid 必须是非空二维数组")
            width = len(grid[0])
            if width == 0 or any(len(row) != width for row in grid):
                raise CutError("格图必须是矩形（每行列数一致且非空）")
            if len(grid) > 500 or width > 500:
                raise CutError("格图尺寸超出允许上限 500x500")

            woven = dict(getattr(session, "woven", {}) or {})
            if not woven:
                raise CutError(f"织机会话 {sid} 没有已织区域，无法登记布卷")
            colors = {int(z): str(c) for z, c in woven.items()}

            seen: Dict[int, Tuple[int, int]] = {}
            for r, row in enumerate(grid):
                for c, cell in enumerate(row):
                    if cell is None:
                        continue
                    if isinstance(cell, bool) or not isinstance(cell, int):
                        raise CutError(
                            f"格图 ({r},{c}) 必须填区域编号整数或 null")
                    zone = cell
                    if zone not in colors:
                        raise CutError(
                            f"格图 ({r},{c}) 区域编号 {zone} 不在会话 {sid} "
                            f"的已织区域 {sorted(colors)} 中")
                    if zone in seen:
                        prev_r, prev_c = seen[zone]
                        raise CutError(
                            f"已织区域 {zone} 在格图中出现多次："
                            f"({prev_r},{prev_c}) 与 ({r},{c})；"
                            "每个已织区域须恰好出现一次")
                    seen[zone] = (r, c)
            if set(seen) != set(colors):
                missing = sorted(set(colors) - set(seen))
                raise CutError(
                    f"格图未覆盖全部已织区域，缺少区域 {missing}；"
                    "每个已织区域须恰好出现一次")

            roll = Roll(roll_id=rid, session_id=str(sid),
                        grid=[[None if v is None else int(v) for v in row]
                              for row in grid],
                        colors=colors, created_at=_now())
            self.rolls[rid] = roll
            self._save_locked()
            return roll

    def list_rolls(self) -> List[dict]:
        with self._lock:
            return [self.roll_view(r) for r in sorted(
                self.rolls.values(), key=lambda r: r.roll_id)]

    def get_roll(self, roll_id: str) -> Roll:
        roll = self.rolls.get(roll_id)
        if roll is None:
            raise CutError(f"布卷不存在: {roll_id}", status=404)
        return roll

    def roll_detail(self, roll_id: str) -> dict:
        with self._lock:
            return self.roll_view(self.get_roll(roll_id))

    # ------------------------------------------------------------ 订单

    def create_order(self, items_data: Any,
                     order_id: Optional[str] = None) -> Order:
        with self._lock:
            oid = str(order_id) if order_id else _new_id("ORDER")
            if oid in self.orders:
                raise CutError(f"订单 ID 已存在: {oid}", status=409)
            if not isinstance(items_data, list) or not items_data:
                raise CutError("订单 items 必须是非空数组（按顺序列出样片）")
            items: List[OrderItem] = []
            for i, spec in enumerate(items_data):
                if not isinstance(spec, dict):
                    raise CutError(f"第 {i} 份样片必须是对象")
                pattern = parse_pattern(spec.get("pattern"))
                margin = spec.get("margin", 0)
                if isinstance(margin, bool) or not isinstance(margin, int):
                    raise CutError(f"第 {i} 份样片 margin 必须是非负整数")
                if margin < 0:
                    raise CutError(f"第 {i} 份样片 margin 不能为负")
                name = spec.get("name")
                items.append(OrderItem(
                    index=i, name=str(name) if name is not None else None,
                    pattern=pattern, margin=margin))
            order = Order(order_id=oid, items=items, created_at=_now())
            self.orders[oid] = order
            self._save_locked()
            return order

    def list_orders(self) -> List[dict]:
        with self._lock:
            return [self.order_view(o) for o in sorted(
                self.orders.values(), key=lambda o: o.order_id)]

    def order_detail(self, order_id: str) -> dict:
        with self._lock:
            order = self.orders.get(order_id)
            if order is None:
                raise CutError(f"订单不存在: {order_id}", status=404)
            return self.order_view(order)

    # ------------------------------------------------------------ 补排

    def _blocked_masks_locked(self) -> Dict[str, int]:
        """当前全局不可用格位：疵点 + 已裁永久耗用 + 全部有效占用。"""
        blocked: Dict[str, int] = {rid: 0 for rid in self.rolls}
        for d in self.defects.values():
            roll = self.rolls.get(d.roll_id)
            if roll is not None:
                blocked[d.roll_id] = blocked.get(d.roll_id, 0) | rect_mask(
                    roll, d.r0, d.c0, d.r1, d.c1)
        for t in self.tickets.values():
            if t.status == "cut":
                roll = self.rolls.get(t.roll_id)
                if roll is not None:
                    blocked[t.roll_id] = blocked.get(t.roll_id, 0) | rect_mask(
                        roll, t.r0, t.c0, t.r1, t.c1)
        for o in self.occupancies.values():
            if o.status in ("reserved", "claimed"):
                blocked[o.roll_id] = blocked.get(o.roll_id, 0) | o.mask
        return blocked

    def arrange(self, order_id: str) -> dict:
        with self._lock:
            order = self.orders.get(order_id)
            if order is None:
                raise CutError(f"订单不存在: {order_id}", status=404)

            blocked = self._blocked_masks_locked()

            # 仍有效占用 / 已满足样片保留不动；只对缺失件重新排。
            candidates = [it for it in order.items if it.state == "missing"]
            options_by_item: List[List[Placement]] = []
            for it in candidates:
                opts: List[Placement] = []
                for roll in sorted(self.rolls.values(),
                                   key=lambda r: r.roll_id):
                    opts.extend(find_placements(
                        roll, it.pattern, it.margin,
                        blocked.get(roll.roll_id, 0)))
                # 跨卷合并后仍按落点键全局升序
                opts.sort(key=lambda p: p.key)
                options_by_item.append(opts)

            k_max, decisions = pack_max_lex(options_by_item, blocked)

            new_occupancies: List[Occupancy] = []
            for cand_i, (it, chosen) in enumerate(zip(candidates, decisions)):
                if chosen is None:
                    if not options_by_item[cand_i]:
                        it.last_reason = "没有满足颜色图与留边的可行落点"
                    else:
                        it.last_reason = (
                            f"材料不足以同时排下更多份（本次最多 {k_max} 份），"
                            "本件按订单顺序列为缺份")
                    continue
                occ = Occupancy(
                    occupancy_id=_new_id("OCC"),
                    order_id=order.order_id,
                    item_index=it.index,
                    roll_id=chosen.roll_id,
                    r0=chosen.r0, c0=chosen.c0, r1=chosen.r1, c1=chosen.c1,
                    inner_r0=chosen.r0 + it.margin,
                    inner_c0=chosen.c0 + it.margin,
                    inner_r1=chosen.r1 - it.margin,
                    inner_c1=chosen.c1 - it.margin,
                    mask=chosen.mask,
                    status="reserved")
                self.occupancies[occ.occupancy_id] = occ
                it.state = "occupied"
                it.occupancy_id = occ.occupancy_id
                it.last_reason = None
                it.events.append({"at": _now(), "kind": "arrange",
                                  "occupancy_id": occ.occupancy_id,
                                  "range": rect_to_view(
                                      occ.roll_id,
                                      (occ.r0, occ.c0, occ.r1, occ.c1))})
                new_occupancies.append(occ)

            self._save_locked()
            view = self.order_view(order)
            return {
                "order_id": order.order_id,
                "arrange": {
                    "max_simultaneous": k_max,
                    "new_placed": len(new_occupancies),
                    "new_occupancy_ids": [o.occupancy_id
                                          for o in new_occupancies],
                },
                "items": view["items"],
                "tickets": view["tickets"],
                "open_tickets": view["open_tickets"],
                "quarantined_cuts": view["quarantined_cuts"],
            }

    # ------------------------------------------------------------ 领单

    def claim(self, occupancy_id: str,
              ticket_id: Optional[str] = None) -> Tuple[Ticket, bool]:
        """凭补排占用领取裁切单；返回 (ticket, replayed)。"""
        with self._lock:
            occ = self.occupancies.get(occupancy_id)
            if occ is None:
                raise CutError(f"占用不存在: {occupancy_id}", status=404)

            if ticket_id is not None:
                existing = self.tickets.get(str(ticket_id))
                if existing is not None:
                    if existing.occupancy_id != occupancy_id:
                        raise CutError(
                            f"裁切单编号 {ticket_id} 已用于另一占用 "
                            f"{existing.occupancy_id}，矛盾的领单请求拒绝",
                            status=409)
                    return existing, True

            if occ.status == "claimed" and occ.ticket_id:
                raise CutError(
                    f"占用 {occupancy_id} 已领取裁切单 {occ.ticket_id}，"
                    "同一块布不能发给两张裁切单", status=409)
            if occ.status != "reserved":
                raise CutError(
                    f"占用 {occupancy_id} 当前状态为 {occ.status}，"
                    "不能领取裁切单（可能已被疵点撤销、未裁释放或已耗用）",
                    status=409)

            tid = str(ticket_id) if ticket_id else _new_id("CUT")
            if tid in self.tickets:
                raise CutError(f"裁切单编号已存在: {tid}", status=409)
            ticket = Ticket(
                ticket_id=tid, occupancy_id=occ.occupancy_id,
                order_id=occ.order_id, item_index=occ.item_index,
                roll_id=occ.roll_id,
                r0=occ.r0, c0=occ.c0, r1=occ.r1, c1=occ.c1)
            self.tickets[tid] = ticket
            occ.status = "claimed"
            occ.ticket_id = tid
            order = self.orders[occ.order_id]
            item = order.items[occ.item_index]
            item.last_ticket_id = tid
            item.events.append({"at": _now(), "kind": "claim",
                                "ticket_id": tid})
            self._save_locked()
            return ticket, False

    def get_ticket(self, ticket_id: str) -> Ticket:
        ticket = self.tickets.get(ticket_id)
        if ticket is None:
            raise CutError(f"裁切单不存在: {ticket_id}", status=404)
        return ticket

    def ticket_detail(self, ticket_id: str) -> dict:
        with self._lock:
            return self.ticket_view(self.get_ticket(ticket_id))

    # ------------------------------------------------------------ 报告

    def report(self, ticket_id: str, result: str) -> dict:
        """报告裁切结果；同编号同结果重送返回原受理结果，矛盾拒绝。"""
        if result not in ("cut", "uncut"):
            raise CutError("报告 result 必须是 'cut'（已裁）或 'uncut'（未裁）")
        with self._lock:
            ticket = self.get_ticket(ticket_id)

            if ticket.status != "open":
                if ticket.result == result:
                    receipt = dict(ticket.receipt or {})
                    receipt["duplicate"] = True
                    receipt["replayed"] = True
                    return receipt
                raise CutError(
                    f"裁切单 {ticket_id} 已报告 '{ticket.result}'，"
                    f"不能改报矛盾结果 '{result}'", status=409)

            order = self.orders.get(ticket.order_id)
            item = (order.items[ticket.item_index]
                    if order is not None and
                    ticket.item_index < len(order.items) else None)
            now = _now()

            # 报告时刻再核对一次疵点（报疵可能先于/后于领单，均已落账）
            defect_ids = [d.defect_id
                          for d in self.defects.values()
                          if d.roll_id == ticket.roll_id and
                          rects_intersect(
                              (d.r0, d.c0, d.r1, d.c1),
                              (ticket.r0, ticket.c0, ticket.r1, ticket.c1))]
            for did in defect_ids:
                if did not in ticket.defect_ids:
                    ticket.defect_ids.append(did)
            quarantined = bool(ticket.defect_ids)

            ticket.status = result
            ticket.result = result
            ticket.closed_at = now

            if result == "uncut":
                occ = self.occupancies.get(ticket.occupancy_id)
                if occ is not None:
                    occ.status = "released"
                if item is not None:
                    item.state = "missing"
                    item.occupancy_id = None
                    item.last_reason = "裁床报告未裁，占用已释放，可再次补排"
                    item.events.append({"at": now, "kind": "report_uncut",
                                       "ticket_id": ticket_id})
                receipt = {
                    "accepted": True, "duplicate": False,
                    "ticket_id": ticket_id, "status": "uncut",
                    "result": "uncut", "order_id": ticket.order_id,
                    "item_index": ticket.item_index,
                    "roll_id": ticket.roll_id,
                    "range": rect_to_view(
                        ticket.roll_id,
                        (ticket.r0, ticket.c0, ticket.r1, ticket.c1)),
                    "occupancy_released": True,
                }
                ticket.receipt = receipt
                self._save_locked()
                return dict(receipt)

            # result == cut：范围永久耗用，生成裁出记录
            cut = CutRecord(
                cut_id=_new_id("CUTREC"), ticket_id=ticket_id,
                order_id=ticket.order_id, item_index=ticket.item_index,
                roll_id=ticket.roll_id,
                r0=ticket.r0, c0=ticket.c0, r1=ticket.r1, c1=ticket.c1,
                quarantined=quarantined, defect_ids=list(ticket.defect_ids),
                created_at=now)
            self.cuts[cut.cut_id] = cut
            occ = self.occupancies.get(ticket.occupancy_id)
            if occ is not None:
                occ.status = "consumed"

            if quarantined:
                # 疵区触及本次范围：实际裁出的样片隔离，订单恢复缺份
                ticket.quarantined = True
                if item is not None:
                    item.state = "missing"
                    item.occupancy_id = None
                    item.satisfied_cut_id = None
                    item.last_reason = (
                        f"裁出记录 {cut.cut_id} 因疵点 {ticket.defect_ids} "
                        "被隔离，原范围永久耗用，可补排")
                    item.events.append({
                        "at": now, "kind": "cut_quarantined",
                        "ticket_id": ticket_id, "cut_id": cut.cut_id,
                        "defect_ids": list(ticket.defect_ids)})
            elif item is not None:
                item.state = "satisfied"
                item.satisfied_cut_id = cut.cut_id
                item.last_reason = None
                item.events.append({"at": now, "kind": "cut_satisfied",
                                    "ticket_id": ticket_id,
                                    "cut_id": cut.cut_id})

            receipt = {
                "accepted": True, "duplicate": False,
                "ticket_id": ticket_id, "status": "cut",
                "result": "cut", "cut_id": cut.cut_id,
                "quarantined": quarantined,
                "defect_ids": list(ticket.defect_ids),
                "order_id": ticket.order_id,
                "item_index": ticket.item_index,
                "roll_id": ticket.roll_id,
                "range": rect_to_view(
                    ticket.roll_id,
                    (ticket.r0, ticket.c0, ticket.r1, ticket.c1)),
                "consumed_permanently": True,
            }
            ticket.receipt = receipt
            self._save_locked()
            return dict(receipt)

    # ------------------------------------------------------------ 报疵

    def add_defect(self, roll_id: str, payload: dict) -> dict:
        with self._lock:
            roll = self.get_roll(roll_id)
            rect = parse_rect_payload(payload, roll)
            reason = payload.get("reason")
            if reason is not None:
                reason = str(reason)
            defect = Defect(
                defect_id=_new_id("DEF"), roll_id=roll_id,
                r0=rect[0], c0=rect[1], r1=rect[2], c1=rect[3],
                reason=reason, created_at=_now())
            self.defects[defect.defect_id] = defect
            drect = (defect.r0, defect.c0, defect.r1, defect.c1)

            revoked: List[dict] = []
            flagged: List[dict] = []
            quarantined_cuts: List[dict] = []

            # 1) 触及尚未领单的占用 -> 撤销占用（其余合格格随占用释放）
            for occ in list(self.occupancies.values()):
                if occ.roll_id != roll_id or occ.status != "reserved":
                    continue
                orect = (occ.r0, occ.c0, occ.r1, occ.c1)
                if not rects_intersect(drect, orect):
                    continue
                occ.status = "revoked"
                occ.note = f"被疵区 {defect.defect_id} 撤销"
                order = self.orders.get(occ.order_id)
                item = (order.items[occ.item_index]
                        if order is not None and
                        occ.item_index < len(order.items) else None)
                if item is not None and item.occupancy_id == occ.occupancy_id:
                    item.state = "missing"
                    item.occupancy_id = None
                    item.last_reason = (
                        f"占用 {occ.occupancy_id} 触及疵区 "
                        f"{defect.defect_id} 已撤销，可重新补排")
                    item.events.append({
                        "at": defect.created_at,
                        "kind": "occupancy_revoked_by_defect",
                        "occupancy_id": occ.occupancy_id,
                        "defect_id": defect.defect_id})
                revoked.append({
                    "occupancy_id": occ.occupancy_id,
                    "order_id": occ.order_id,
                    "item_index": occ.item_index,
                    "range": rect_to_view(occ.roll_id, orect)})

            # 2) 触及已领单（仍 open）的裁切单 -> 标记隔离待结案，
            #    原单继续独占原范围，等裁床报告。
            for ticket in list(self.tickets.values()):
                if ticket.roll_id != roll_id or ticket.status != "open":
                    continue
                trect = (ticket.r0, ticket.c0, ticket.r1, ticket.c1)
                if not rects_intersect(drect, trect):
                    continue
                if defect.defect_id not in ticket.defect_ids:
                    ticket.defect_ids.append(defect.defect_id)
                ticket.quarantined = True
                flagged.append(self.ticket_view(ticket))

            # 3) 触及已裁范围 -> 该次裁出记录立即隔离，订单恢复缺份，
            #    原范围仍永久耗用。
            for cut in list(self.cuts.values()):
                if cut.roll_id != roll_id:
                    continue
                crect = (cut.r0, cut.c0, cut.r1, cut.c1)
                if not rects_intersect(drect, crect):
                    continue
                if defect.defect_id not in cut.defect_ids:
                    cut.defect_ids.append(defect.defect_id)
                already = cut.quarantined
                cut.quarantined = True
                ticket = self.tickets.get(cut.ticket_id)
                if ticket is not None:
                    ticket.quarantined = True
                    if defect.defect_id not in ticket.defect_ids:
                        ticket.defect_ids.append(defect.defect_id)
                order = self.orders.get(cut.order_id)
                item = (order.items[cut.item_index]
                        if order is not None and
                        cut.item_index < len(order.items) else None)
                if (not already and item is not None
                        and item.state == "satisfied"
                        and item.satisfied_cut_id == cut.cut_id):
                    item.state = "missing"
                    item.satisfied_cut_id = None
                    item.last_reason = (
                        f"已裁样片 {cut.cut_id} 触及疵区 "
                        f"{defect.defect_id} 已隔离，原范围永久耗用，可补排")
                    item.events.append({
                        "at": defect.created_at,
                        "kind": "cut_quarantined_by_defect",
                        "cut_id": cut.cut_id,
                        "ticket_id": cut.ticket_id,
                        "defect_id": defect.defect_id})
                quarantined_cuts.append(self.cut_view(cut))

            self._save_locked()
            return {
                "defect": self.defect_view(defect),
                "revoked_occupancies": revoked,
                "flagged_tickets": flagged,
                "quarantined_cuts": quarantined_cuts,
            }

    # ------------------------------------------------------------ 隔离查询

    def quarantined(self) -> List[dict]:
        with self._lock:
            return [self.cut_view(c) for c in sorted(
                self.cuts.values(), key=lambda c: c.created_at)
                if c.quarantined]
