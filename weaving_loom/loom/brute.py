"""小织机穷举对照验证。

穷举器独立生成每把梭子的候选动作、独立维护最优解，
仅与求解器共用 model.apply_beat 的合法性判定（保证两边对规则的理解一致），
用于交叉验证 solver 的排序最优性。
"""
from __future__ import annotations

import random
from typing import Dict, List, Optional, Tuple

from .model import (Action, Fixture, LoomError, ShuttleState,
                    apply_beat, canonical_actions, initial_states)
from .solver import Plan, beat_key, solve

BruteBest = Optional[Tuple[Tuple, Plan]]


def brute_force(fixture: Fixture,
                pattern: List[List[Tuple[int, str]]],
                start_beat: int = 1,
                states: Optional[Dict[str, ShuttleState]] = None,
                already_woven: Optional[Dict[int, str]] = None,
                horizon: Optional[int] = None
                ) -> Tuple[bool, Optional[dict]]:
    if states is None:
        states = initial_states(fixture)
    if already_woven is None:
        already_woven = {}
    if horizon is None:
        max_gate = max((max(g.beats) for g in fixture.gates if g.beats),
                       default=start_beat - 1)
        horizon = max(start_beat + len(pattern) - 1, max_gate)

    best: BruteBest = None
    gate_by_shuttle: Dict[str, List] = {sid: [] for sid in fixture.shuttle_order}
    for g in fixture.gates:
        gate_by_shuttle[g.shuttle_id].append(g)

    def raw_options(sid: str, st: ShuttleState, beat: int,
                    row: List[Tuple[int, str]]) -> List[Action]:
        opts: List[Action] = [("wait", sid, None)]
        spec = fixture.shuttles[sid]
        if spec.capacity > 0 and (st.thread != spec.capacity
                                  or st.color != spec.color):
            opts.append(("replace", sid, None))
        wanted = {z: c for z, c in row}
        for g in gate_by_shuttle[sid]:
            if (g.src == st.position and beat in g.beats
                    and g.dst in wanted and st.color == wanted[g.dst]
                    and st.thread > 0):
                opts.append(("move", sid, g.dst))
        return opts

    def walk(row_idx: int, beat: int,
             sts: Dict[str, ShuttleState],
             woven: Dict[int, str],
             plan_so_far: Plan,
             replaces_so_far: int) -> None:
        nonlocal best
        if row_idx == len(pattern):
            seq = tuple(beat_key(acts) for _, acts in plan_so_far)
            metric = (replaces_so_far, len(plan_so_far), seq)
            cand = (metric, list(plan_so_far))
            if best is None or metric < best[0]:
                best = cand
            return
        if beat > horizon or len(pattern) - row_idx > horizon - beat + 1:
            return

        row = pattern[row_idx]
        option_sets = [raw_options(sid, sts[sid], beat, row)
                       for sid in fixture.shuttle_order]

        def loop(i: int, combo: List[Action]) -> None:
            if i == len(option_sets):
                try:
                    outcome = apply_beat(fixture, sts, combo, beat, woven,
                                         required_row=row)
                except LoomError:
                    return
                new_woven = dict(woven)
                new_woven.update(outcome.woven)
                plan_so_far.append((beat, canonical_actions(combo)))
                walk(row_idx + (1 if outcome.moves else 0), beat + 1,
                     outcome.states, new_woven, plan_so_far,
                     replaces_so_far + sum(1 for a in combo
                                           if a[0] == "replace"))
                plan_so_far.pop()
                return
            for opt in option_sets[i]:
                loop(i + 1, combo + [opt])

        loop(0, [])

    walk(0, start_beat, states, dict(already_woven), [], 0)

    if best is None:
        solver_res = solve(fixture, pattern, start_beat, states,
                           already_woven, horizon)
        if solver_res.feasible:
            return False, {"reason": "穷举无解但求解器给出解",
                           "solver": solver_res.to_json()}
        return True, None

    metric, plan = best
    solver_res = solve(fixture, pattern, start_beat, states,
                       already_woven, horizon)
    if not solver_res.feasible:
        return False, {"reason": "穷举有解但求解器判无解",
                       "brute": {"metric": metric, "plan": plan}}
    s_metric = (solver_res.replace_count,
                solver_res.end_beat - start_beat + 1,
                tuple(beat_key(acts) for _, acts in (solver_res.plan or [])))
    if s_metric != metric or (solver_res.plan or []) != plan:
        return False, {
            "reason": "最优解不一致",
            "brute": {"metric": metric,
                      "plan": [{"beat": b, "actions": list(a)}
                               for b, a in plan]},
            "solver": {"metric": s_metric,
                       "plan": [{"beat": b, "actions": list(a)}
                                for b, a in (solver_res.plan or [])]}}
    return True, {"metric": {"replace_count": metric[0],
                             "beat_count": metric[1]},
                  "plan": [{"beat": b, "actions": list(a)}
                           for b, a in plan]}


# ---------------------------------------------------------------- 随机夹具

def random_fixture(rng: random.Random, n_shuttles: int = 2,
                   n_zones: int = 3, colors=("R", "B", "G")) -> dict:
    zones = list(range(n_zones))
    shuttles = []
    used_positions: Dict[int, str] = {}
    for i in range(n_shuttles):
        sid = f"S{i + 1}"
        color = rng.choice(list(colors))
        cap = rng.randint(1, 4)
        thread = rng.randint(1, cap)
        # 非空梭初始位置不撞区
        candidates = [z for z in zones if z not in used_positions]
        pos = rng.choice(candidates)
        used_positions[pos] = sid
        shuttles.append({"id": sid, "color": color, "position": pos,
                         "thread": thread, "capacity": cap})

    gates = []
    gi = 0
    beat_choices = [1, 2, 3, 4, 5, 6]
    for sh in shuttles:
        sid = sh["id"]
        n_gates = rng.randint(1, max(1, n_zones - 1))
        pairs = rng.sample([(a, b) for a in zones for b in zones if a != b],
                           k=min(n_gates, n_zones * (n_zones - 1)))
        for src, dst in pairs:
            gi += 1
            nb = rng.randint(1, 3)
            beats = sorted(rng.sample(beat_choices, k=min(nb, len(beat_choices))))
            gates.append({"id": f"G{gi}", "shuttle": sid, "src": src,
                          "dst": dst, "beats": beats})

    conflicts = []
    if len(gates) >= 2 and rng.random() < 0.5:
        a, b = rng.sample(gates, 2)
        conflicts.append([a["id"], b["id"]])

    return {"shuttles": shuttles, "gates": gates, "conflicts": conflicts}


def random_pattern(rng: random.Random, fixture: dict,
                   n_rows: int = 2) -> list:
    """从梭子真实可达的门目标里挑单元，提高可解实例比例。"""
    reachable = {}
    for sh in fixture["shuttles"]:
        for g in fixture["gates"]:
            if g["shuttle"] == sh["id"]:
                reachable.setdefault(g["dst"], set()).add(sh["color"])
    if not reachable:
        return [[[0, fixture["shuttles"][0]["color"]]]]
    zones = sorted(reachable)
    rows = []
    for _ in range(n_rows):
        k = rng.randint(1, min(2, len(zones)))
        picked = rng.sample(zones, k)
        rows.append([[z, rng.choice(sorted(reachable[z]))]
                     for z in sorted(picked)])
    return rows


def crosscheck_random(iterations: int = 200, seed: int = 20261201) -> dict:
    rng = random.Random(seed)
    mismatches = []
    checked = 0
    feasible_cases = 0
    for _ in range(iterations):
        n_sh = rng.randint(1, 2)
        n_zones = rng.randint(2, 3)
        fx = random_fixture(rng, n_shuttles=n_sh, n_zones=n_zones)
        pat = random_pattern(rng, fx, n_rows=rng.randint(1, 2))
        from .model import parse_fixture, parse_pattern
        try:
            fixture = parse_fixture(fx)
            pattern = parse_pattern(pat)
        except LoomError:
            continue
        ok, detail = brute_force(fixture, pattern)
        checked += 1
        if detail is not None and ok:
            feasible_cases += 1
        if not ok:
            mismatches.append({"fixture": fx, "pattern": pat, "detail": detail})
            if len(mismatches) >= 5:
                break
    return {"checked": checked, "feasible_cases": feasible_cases,
            "mismatches": mismatches,
            "passed": not mismatches}
