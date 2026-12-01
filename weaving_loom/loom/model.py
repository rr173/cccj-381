"""织造工坊实训机：领域模型与逐拍合法性校验。

动作 (action) 用统一三元组表示：
    ("wait", shuttle_id, None)      空等
    ("replace", shuttle_id, None)   换上一整梭新线（容量由夹具给定，覆盖余线）
    ("move", shuttle_id, target)    沿门移动到邻区并织入一个单元（耗 1 单位线）
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

Action = Tuple[str, str, Optional[int]]


class LoomError(Exception):
    """输入/状态机可预期错误（映射为 4xx HTTP）。"""


@dataclass(frozen=True)
class Gate:
    gate_id: str
    shuttle_id: str
    src: int
    dst: int
    beats: Tuple[int, ...]  # 该门可用的拍号（绝对拍号）


@dataclass
class ShuttleSpec:
    shuttle_id: str
    color: Optional[str]   # None 表示空梭
    position: int
    thread: int
    capacity: int          # 换线时装入的单位数（与换线操作次数排序无关）


@dataclass
class Fixture:
    shuttles: Dict[str, ShuttleSpec]
    gates: List[Gate]
    conflicts: Tuple[Tuple[str, str], ...]  # 不可同拍并行的门 ID 对
    shuttle_order: Tuple[str, ...]

    def gates_for(self, shuttle_id: str) -> List[Gate]:
        return [g for g in self.gates if g.shuttle_id == shuttle_id]


@dataclass
class BeatOutcome:
    states: Dict[str, "ShuttleState"]
    moves: List[Action]          # 本拍实际发生的移动
    woven: Dict[int, str]        # 本拍新织入的单元：区域 -> 颜色


@dataclass
class ShuttleState:
    shuttle_id: str
    color: Optional[str]
    position: int
    thread: int

    def key(self) -> Tuple[str, Optional[str], int, int]:
        return (self.shuttle_id, self.color, self.position, self.thread)


# ---------------------------------------------------------------- 解析

def parse_fixture(data: dict) -> Fixture:
    if not isinstance(data, dict):
        raise LoomError("fixture 必须是对象")
    sh_raw = data.get("shuttles")
    if not isinstance(sh_raw, list) or not sh_raw:
        raise LoomError("fixture.shuttles 必须是非空数组")
    shuttles: Dict[str, ShuttleSpec] = {}
    order: List[str] = []
    for item in sh_raw:
        for f in ("id", "position", "capacity"):
            if f not in item:
                raise LoomError(f"梭子定义缺少字段 {f}: {item!r}")
        sid = str(item["id"])
        if sid in shuttles:
            raise LoomError(f"梭子 ID 重复: {sid}")
        capacity = int(item["capacity"])
        thread = int(item.get("thread", 0))
        if capacity < 0 or thread < 0 or thread > capacity:
            raise LoomError(f"梭子 {sid} 余线非法（需 0 <= thread <= capacity）")
        color = item.get("color")
        if color is not None:
            color = str(color)
        spec = ShuttleSpec(sid, color, int(item["position"]), thread, capacity)
        shuttles[sid] = spec
        order.append(sid)
    order.sort()

    gates: List[Gate] = []
    seen_gates = set()
    for item in data.get("gates", []):
        for f in ("id", "shuttle", "src", "dst", "beats"):
            if f not in item:
                raise LoomError(f"门定义缺少字段 {f}: {item!r}")
        gid = str(item["id"])
        if gid in seen_gates:
            raise LoomError(f"门 ID 重复: {gid}")
        seen_gates.add(gid)
        sid = str(item["shuttle"])
        if sid not in shuttles:
            raise LoomError(f"门 {gid} 引用了不存在的梭子 {sid}")
        beats = tuple(int(b) for b in item["beats"])
        if len(set(beats)) != len(beats):
            raise LoomError(f"门 {gid} 的可用拍号重复")
        gates.append(Gate(gid, sid, int(item["src"]), int(item["dst"]), beats))

    conflicts: List[Tuple[str, str]] = []
    for pair in data.get("conflicts", []):
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise LoomError(f"冲突对必须是两个门 ID: {pair!r}")
        a, b = str(pair[0]), str(pair[1])
        if a not in seen_gates or b not in seen_gates:
            raise LoomError(f"冲突对引用了不存在的门: {pair!r}")
        conflicts.append(tuple(sorted((a, b))))
    return Fixture(shuttles, gates, tuple(conflicts), tuple(order))


def parse_pattern(data: list) -> List[List[Tuple[int, str]]]:
    """图样：每行是 [(区域, 颜色), ...]。

    同一行内同一区域只允许出现一次；多把同色梭同拍织同一区时，
    图样里该区写一个单元即可。
    """
    if not isinstance(data, list) or not data:
        raise LoomError("pattern 必须是非空数组")
    rows: List[List[Tuple[int, str]]] = []
    for r, row in enumerate(data):
        if not isinstance(row, list):
            raise LoomError(f"图样第 {r} 行必须是数组")
        parsed: List[Tuple[int, str]] = []
        seen: Dict[int, str] = {}
        for cell in row:
            if not isinstance(cell, (list, tuple)) or len(cell) != 2:
                raise LoomError(f"图样第 {r} 行单元必须是 [区域, 颜色]: {cell!r}")
            zone, color = int(cell[0]), str(cell[1])
            if zone in seen:
                raise LoomError(
                    f"图样第 {r} 行区域 {zone} 重复（同区多梭同色请只写一个单元）")
            seen[zone] = color
            parsed.append((zone, color))
        rows.append(parsed)
    return rows


def initial_states(fixture: Fixture) -> Dict[str, ShuttleState]:
    return {
        sid: ShuttleState(sid, spec.color, spec.position, spec.thread)
        for sid, spec in fixture.shuttles.items()
    }


# ---------------------------------------------------------------- 动作工具

def action_sort_key(act: Action) -> Tuple[str, str, int]:
    """逐拍按梭 ID 排序后的动作择优用键（动作顺序：空等 < 换线 < 移动；移动按目标升序）。"""
    kind, sid, target = act
    order = {"wait": 0, "replace": 1, "move": 2}[kind]
    return (sid, order, target if target is not None else -1)


def canonical_actions(actions: List[Action]) -> List[Action]:
    return sorted(actions, key=action_sort_key)


def action_to_json(act: Action) -> dict:
    kind, sid, target = act
    out = {"shuttle": sid, "action": kind}
    if kind == "move":
        out["target"] = target
    return out


def action_from_json(data: dict) -> Action:
    kind = data.get("action")
    sid = str(data.get("shuttle", ""))
    if kind == "move":
        if "target" not in data:
            raise LoomError("move 动作缺少 target")
        return ("move", sid, int(data["target"]))
    if kind in ("wait", "replace"):
        return (kind, sid, None)
    raise LoomError(f"未知动作类型: {kind!r}")


# ---------------------------------------------------------------- 逐拍校验

def apply_beat(fixture: Fixture,
               states: Dict[str, ShuttleState],
               actions: List[Action],
               beat_no: int,
               already_woven: Dict[int, str],
               required_row: Optional[List[Tuple[int, str]]] = None
               ) -> BeatOutcome:
    """把一拍动作作用到状态上；任何约束被破坏即抛 LoomError。

    required_row 给定时，本拍若有移动就必须恰好织完该行（允许整拍空等）。
    """
    by_id = {a[1]: a for a in actions}
    if set(by_id) != set(fixture.shuttle_order):
        raise LoomError(
            f"拍 {beat_no} 动作必须覆盖且仅覆盖全部梭子一次，"
            f"缺 {sorted(set(fixture.shuttle_order) - set(by_id))}，"
            f"多 {sorted(set(by_id) - set(fixture.shuttle_order))}")

    gate_lookup: Dict[Tuple[str, int], Gate] = {}
    for g in fixture.gates:
        gate_lookup.setdefault((g.shuttle_id, g.dst), g)

    next_states: Dict[str, ShuttleState] = {}
    moves: List[Action] = []
    used_gates: List[str] = []
    targets: Dict[int, List[str]] = {}

    for act in canonical_actions(actions):
        kind, sid, target = act
        st = states[sid]
        spec = fixture.shuttles[sid]

        if kind == "wait":
            next_states[sid] = ShuttleState(sid, st.color, st.position, st.thread)

        elif kind == "replace":
            # 换上一整梭新线：容量由夹具给定，覆盖旧余线/旧颜色。
            next_states[sid] = ShuttleState(sid, spec.color, st.position, spec.capacity)

        elif kind == "move":
            assert target is not None
            gate = gate_lookup.get((sid, target))
            if gate is None:
                raise LoomError(f"拍 {beat_no} 梭 {sid} 没有通向区域 {target} 的门")
            if beat_no not in gate.beats:
                raise LoomError(
                    f"拍 {beat_no} 门 {gate.gate_id}（梭 {sid} -> {target}）不可用，"
                    f"可用拍为 {list(gate.beats)}")
            if st.position != gate.src:
                raise LoomError(
                    f"拍 {beat_no} 梭 {sid} 位于 {st.position}，门 {gate.gate_id} "
                    f"要求从 {gate.src} 出发")
            if st.thread <= 0:
                raise LoomError(f"拍 {beat_no} 梭 {sid} 余线为 0，无法织入")
            if st.color is None:
                raise LoomError(f"拍 {beat_no} 梭 {sid} 是空梭，无法织入")
            if target in already_woven:
                raise LoomError(
                    f"拍 {beat_no} 区域 {target} 已有布面（{already_woven[target]}），不可重复织入")
            moves.append(act)
            used_gates.append(gate.gate_id)
            targets.setdefault(target, []).append(sid)
            next_states[sid] = ShuttleState(
                sid, st.color, target, st.thread - 1)
        else:  # pragma: no cover
            raise LoomError(f"未知动作类型: {kind!r}")

    # 同拍移动目标不可撞区：同色同区允许（共同织入同一颜色，布面一致），
    # 异色同区会在同一布面单元上产生冲突颜色，直接拒绝。
    movers = {sid for _, sid, _ in moves}
    for zone, sids in targets.items():
        if len(sids) > 1:
            colors = {states[s].color for s in sids}
            if len(colors) > 1:
                raise LoomError(
                    f"拍 {beat_no} 多把梭子以不同颜色同时进入区域 {zone}: {sids}")

    # 夹具冲突对：列出的两条移动不能同拍并行（即使看似可以串成同拍也不行）
    used = set(used_gates)
    for a, b in fixture.conflicts:
        if a in used and b in used:
            raise LoomError(f"拍 {beat_no} 门 {a} 与 {b} 属同拍冲突对，不可并行")

    # 同拍结束时非空梭（余线 > 0）约束：
    #   * 静止的非空梭不能与任何非空梭同位（占位不许被进入、也不许并列停靠）；
    #   * 仅当同区的非空梭本拍全部由移动进入且同色时，允许汇聚（共同织入）；
    #   * 非空梭之间不能互换位置。
    non_empty = [s for s in next_states.values() if s.thread > 0]
    pos_map: Dict[int, List[str]] = {}
    for s in non_empty:
        pos_map.setdefault(s.position, []).append(s.shuttle_id)
    for pos, sids in pos_map.items():
        if len(sids) <= 1:
            continue
        if not all(sid in movers for sid in sids):
            raise LoomError(
                f"拍 {beat_no} 结束时非空梭 {sorted(sids)} 同处区域 {pos}，"
                f"其中存在静止占位梭，汇聚被禁止")
        colors = {next_states[sid].color for sid in sids}
        if len(colors) > 1:
            raise LoomError(
                f"拍 {beat_no} 结束时非空梭 {sorted(sids)} 以不同颜色同处区域 {pos}")
    for i, a in enumerate(non_empty):
        for b in non_empty[i + 1:]:
            if (states[a.shuttle_id].position == b.position
                    and states[b.shuttle_id].position == a.position):
                raise LoomError(
                    f"拍 {beat_no} 梭 {a.shuttle_id} 与 {b.shuttle_id} 互换位置，被禁止")

    woven: Dict[int, str] = {}
    if moves:
        if required_row is None:
            for act in moves:
                _, sid, target = act
                woven[target] = states[sid].color  # type: ignore[assignment]
        else:
            wanted = {zone: color for zone, color in required_row}
            got = {act[2]: states[act[1]].color for act in moves}
            if set(got) != set(wanted):
                raise LoomError(
                    f"拍 {beat_no} 织入区域 {sorted(got)} 与图样该行要求 {sorted(wanted)} 不一致")
            for zone, color in got.items():
                if wanted[zone] != color:
                    raise LoomError(
                        f"拍 {beat_no} 区域 {zone} 织入颜色 {color!r}，图样要求 {wanted[zone]!r}")
            woven = got

    return BeatOutcome(next_states, canonical_actions(moves), woven)
