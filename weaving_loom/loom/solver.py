"""按拍排梭求解器。

排序目标（字典序，逐级择优）：
  1. 换线操作总次数最少（与每次装入多少单位线无关）
  2. 总拍数最少
  3. 逐拍、按梭 ID 排序后的动作序列字典序最小
     （动作顺序：空等 < 换线 < 移动；移动再按目标编号升序）

图样语义：一个有移动的拍必须恰好织完当前图样行的全部单元；
整拍空等不推进图样行，只用于等待门的可用拍。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .model import (Action, BeatOutcome, Fixture, LoomError, ShuttleState,
                    action_sort_key, apply_beat, canonical_actions,
                    initial_states)

Plan = List[Tuple[int, List[Action]]]


@dataclass
class SolveResult:
    feasible: bool
    plan: Optional[Plan] = None
    replace_count: int = 0
    end_beat: int = 0
    blocker: Optional[dict] = None  # 无解时的一处约束阻塞位置

    def to_json(self) -> dict:
        if not self.feasible:
            return {"feasible": False, "blocker": self.blocker}
        return {
            "feasible": True,
            "replace_count": self.replace_count,
            "end_beat": self.end_beat,
            "plan": [
                {"beat": b, "actions": [
                    {"shuttle": sid, "action": k,
                     **({"target": t} if k == "move" else {})}
                    for k, sid, t in acts]}
                for b, acts in self.plan or []
            ],
        }


def beat_key(actions: List[Action]) -> Tuple:
    return tuple(action_sort_key(a) for a in canonical_actions(actions))


def _default_horizon(fixture: Fixture, rows: int, start_beat: int) -> int:
    max_gate = max((max(g.beats) for g in fixture.gates if g.beats),
                   default=start_beat - 1)
    return max(start_beat + rows - 1, max_gate)


def solve(fixture: Fixture,
          pattern: List[List[Tuple[int, str]]],
          start_beat: int = 1,
          states: Optional[Dict[str, ShuttleState]] = None,
          already_woven: Optional[Dict[int, str]] = None,
          horizon: Optional[int] = None) -> SolveResult:
    if states is None:
        states = initial_states(fixture)
    if already_woven is None:
        already_woven = {}
    if horizon is None:
        horizon = _default_horizon(fixture, len(pattern), start_beat)

    # 图样与已有布面冲突 -> 直接定位阻塞
    for r, row in enumerate(pattern):
        for zone, color in row:
            if zone in already_woven:
                return SolveResult(False, blocker={
                    "kind": "already_woven",
                    "pattern_row": r,
                    "zone": zone,
                    "required_color": color,
                    "existing_color": already_woven[zone],
                    "reason": f"区域 {zone} 已有布面，图样第 {r} 行要求再次织入，不可重复织入",
                })

    memo: Dict[Tuple, Tuple[Tuple, Plan]] = {}

    def state_key(row_idx: int, beat: int,
                  sts: Dict[str, ShuttleState]) -> Tuple:
        return (row_idx, beat,
                tuple(sts[sid].key() for sid in fixture.shuttle_order))

    def candidates(sid: str, st: ShuttleState, beat: int,
                   row: List[Tuple[int, str]]) -> List[Action]:
        """单梭在本拍的候选动作。"""
        opts: List[Action] = [("wait", sid, None)]
        spec = fixture.shuttles[sid]
        # 换线：容量必须为正；颜色恢复为夹具颜色，余线恢复为整梭容量
        if spec.capacity > 0 and (st.thread != spec.capacity
                                  or st.color != spec.color):
            opts.append(("replace", sid, None))
        wanted = {zone: color for zone, color in row}
        for g in fixture.gates_for(sid):
            if (g.shuttle_id == sid and g.src == st.position
                    and beat in g.beats and g.dst in wanted
                    and st.color == wanted[g.dst] and st.thread > 0):
                opts.append(("move", sid, g.dst))
        return opts

    def dfs(row_idx: int, beat: int,
            sts: Dict[str, ShuttleState],
            woven: Dict[int, str]) -> Optional[Tuple[Tuple, Plan]]:
        if row_idx == len(pattern):
            return ((0, 0, ()), [])
        if beat > horizon:
            return None
        # 剩余图样行数不可能在剩余拍内织完（每拍至多推进一行）
        if len(pattern) - row_idx > horizon - beat + 1:
            return None
        key = state_key(row_idx, beat, sts)
        if key in memo:
            return memo[key]

        row = pattern[row_idx]
        per_shuttle = [candidates(sid, sts[sid], beat, row)
                       for sid in fixture.shuttle_order]

        best: Optional[Tuple[Tuple, Plan]] = None

        def consider(combo: List[Action]) -> None:
            nonlocal best
            try:
                outcome: BeatOutcome = apply_beat(
                    fixture, sts, combo, beat, woven,
                    required_row=row)
            except LoomError:
                return
            new_woven = dict(woven)
            new_woven.update(outcome.woven)
            advanced = bool(outcome.moves)
            sub = dfs(row_idx + (1 if advanced else 0), beat + 1,
                      outcome.states, new_woven)
            if sub is None:
                return
            sub_key, sub_plan = sub
            replaces = sum(1 for a in combo if a[0] == "replace")
            full_key = (replaces + sub_key[0], 1 + sub_key[1],
                        (beat_key(combo),) + sub_key[2])
            cand = (full_key, [(beat, canonical_actions(combo))] + sub_plan)
            if best is None or cand[0] < best[0]:
                best = cand

        # 笛卡尔积：梭数与每梭候选都很小
        def expand(i: int, acc: List[Action]) -> None:
            if i == len(per_shuttle):
                consider(acc)
                return
            for opt in per_shuttle[i]:
                expand(i + 1, acc + [opt])

        expand(0, [])
        memo[key] = best
        return best

    found = dfs(0, start_beat, states, dict(already_woven))
    if found is None:
        return SolveResult(False, blocker=_diagnose(
            fixture, pattern, start_beat, states, already_woven, horizon))
    (rc, beats, _seq), plan = found
    return SolveResult(True, plan=plan, replace_count=rc,
                       end_beat=start_beat + beats - 1)


# ---------------------------------------------------------------- 无解诊断

def _earliest_arrival(fixture: Fixture, sid: str,
                      st: ShuttleState, target: int,
                      start_beat: int, horizon: int) -> Optional[int]:
    """对单把梭子做带拍号的 BFS，返回最早可到达 target 的拍；允许途中换线。"""
    spec = fixture.shuttles[sid]
    if spec.color != st.color and st.thread == 0:
        # 状态颜色与夹具颜色不一致且无余线：换线后可恢复（换线不改变可达区域结构）
        pass
    seen = {(st.position, st.thread, start_beat)}
    frontier = [(st.position, st.thread, start_beat)]
    while frontier:
        pos, thread, beat = frontier.pop(0)
        if beat > horizon:
            continue
        for g in fixture.gates_for(sid):
            if g.src != pos or beat not in g.beats or thread <= 0:
                continue
            nt = thread - 1
            nb = beat + 1
            if g.dst == target:
                return beat
            mark = (g.dst, nt, nb)
            if mark not in seen and nb <= horizon:
                seen.add(mark)
                frontier.append(mark)
        # 换线等一拍
        if spec.capacity > 0:
            mark = (pos, spec.capacity, beat + 1)
            if mark not in seen and beat + 1 <= horizon:
                seen.add(mark)
                frontier.append(mark)
    return None


def _diagnose(fixture: Fixture,
              pattern: List[List[Tuple[int, str]]],
              start_beat: int,
              states: Dict[str, ShuttleState],
              woven: Dict[int, str],
              horizon: int) -> dict:
    """给出一处约束阻塞位置（取第一个未完成行的第一个单元）。"""
    # 恢复场景下已完成行已从 pattern 中剔除，故未完成首行即 pattern[0]
    row = pattern[0]
    zone, color = row[0]
    per_shuttle: List[dict] = []
    any_reachable = False
    for sid in fixture.shuttle_order:
        st = states[sid]
        spec = fixture.shuttles[sid]
        entry = {"shuttle": sid, "reachable": False, "reason": ""}
        if spec.color != color and st.color != color:
            entry["reason"] = f"梭线颜色为 {spec.color!r}，需求 {color!r}"
        elif st.thread <= 0 and spec.capacity <= 0:
            entry["reason"] = "余线为 0 且夹具容量为 0，无法换线"
        else:
            arrival = _earliest_arrival(
                fixture, sid, st, zone, start_beat, horizon)
            if arrival is None:
                entry["reason"] = (
                    f"拍窗口 {start_beat}..{horizon} 内没有可用门序列到达区域 {zone}")
            else:
                entry["reachable"] = True
                entry["earliest_beat"] = arrival
                any_reachable = True
        per_shuttle.append(entry)

    if not any_reachable:
        reason = (f"图样剩余首行区域 {zone}（颜色 {color!r}）"
                  f"在拍窗口 {start_beat}..{horizon} 内无任何梭子可织入")
    else:
        reason = (f"区域 {zone} 单梭可达，但同拍联合约束（门冲突对/结束同位/互换位置/"
                  f"目标撞区/整行须同拍织完）在拍窗口 {start_beat}..{horizon} 内无可行组合")
    return {
        "kind": "unsatisfiable_cell",
        "pattern_row": 0,
        "zone": zone,
        "required_color": color,
        "beat_window": [start_beat, horizon],
        "shuttle_report": per_shuttle,
        "reason": reason,
    }
