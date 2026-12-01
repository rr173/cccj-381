"""机器适配器会话状态机：计划下达、逐拍回执、暂停核对、换梭、恢复。

关键事实纪律：
  * 计划下达不算已织，事实只来自已受理的实际回执；
  * 暂停回执带至末拍的完整累计实况，已经受理的拍须逐拍吻合，否则拒绝暂停；
  * 缺少的拍只能由累计记录补齐，不允许从计划猜测；
  * 换梭前必须暂停，取走的是这一刻实际位置的梭子，替代只更新未来动作；
  * 恢复计划不能再发已执行过的拍号；可重用前计划还未发出的同一动作；
  * 携带已取消/已取代计划、超出其确认前缀的迟到回执一律拒绝。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .model import (Action, Fixture, LoomError, ShuttleState,
                    action_from_json, apply_beat, canonical_actions,
                    parse_fixture, parse_pattern)
from .solver import Plan, SolveResult, solve


class InfeasibleError(LoomError):
    def __init__(self, blocker: dict):
        super().__init__(blocker.get("reason", "无解"))
        self.blocker = blocker


@dataclass
class PlanInfo:
    version: int
    schedule: List[Tuple[int, List[Action]]]
    by_beat: Dict[int, List[Action]]
    start_beat: int
    end_beat: int
    rows_from: int
    replace_count: int
    status: str = "active"          # active / superseded / cancelled / complete
    dispatched: set = field(default_factory=set)
    executed: set = field(default_factory=set)
    confirmed_prefix: int = 0       # 被取代/取消时的最后已执行拍
    reused_beats: set = field(default_factory=set)
    based_on: Optional[int] = None

    def to_json(self) -> dict:
        return {
            "version": self.version,
            "status": self.status,
            "start_beat": self.start_beat,
            "end_beat": self.end_beat,
            "rows_from": self.rows_from,
            "replace_count": self.replace_count,
            "confirmed_prefix": self.confirmed_prefix,
            "dispatched_beats": sorted(self.dispatched),
            "executed_beats": sorted(self.executed),
            "reused_beats": sorted(self.reused_beats),
            "based_on": self.based_on,
            "schedule": [
                {"beat": b,
                 "reused": b in self.reused_beats,
                 "actions": [
                     {"shuttle": sid, "action": k,
                      **({"target": t} if k == "move" else {})}
                     for k, sid, t in acts]}
                for b, acts in self.schedule
            ],
        }


@dataclass
class SwapRecord:
    beat: int
    position: int
    shuttle: str
    old: dict
    new: dict


class Session:
    def __init__(self, session_id: str, fixture_data: dict,
                 pattern_data: list, horizon: Optional[int] = None):
        self.session_id = session_id
        self.fixture: Fixture = parse_fixture(fixture_data)
        self.pattern: List[List[Tuple[int, str]]] = parse_pattern(pattern_data)
        self.horizon = horizon
        self.states: Dict[str, ShuttleState] = {
            sid: ShuttleState(sid, spec.color, spec.position, spec.thread)
            for sid, spec in self.fixture.shuttles.items()}
        self._validate_initial_positions()
        self.woven: Dict[int, str] = {}
        self.rows_done = 0
        self.last_executed_beat = 0
        self.status = "active"          # active / paused / completed
        self.plans: Dict[int, PlanInfo] = {}
        self.current_version: Optional[int] = None
        self.executed_versions: Dict[int, int] = {}   # 已执行拍 -> 计划版本
        self.swap_log: List[SwapRecord] = []
        self.rejected_receipts: List[dict] = []

        result = self._solve_from_here()
        if not result.feasible:
            raise InfeasibleError(result.blocker or {})
        self._install_plan(result, based_on=None)

    # ------------------------------------------------------------ 内部工具

    def _validate_initial_positions(self) -> None:
        pos: Dict[int, List[str]] = {}
        for st in self.states.values():
            if st.thread > 0:
                pos.setdefault(st.position, []).append(st.shuttle_id)
        for zone, sids in pos.items():
            if len(sids) > 1:
                raise LoomError(
                    f"初始布局非法：非空梭 {sorted(sids)} 同处区域 {zone}")

    def _solve_from_here(self,
                         horizon: Optional[int] = None) -> SolveResult:
        remaining = self.pattern[self.rows_done:]
        return solve(
            self.fixture, remaining,
            start_beat=self.last_executed_beat + 1,
            states={sid: ShuttleState(s.shuttle_id, s.color, s.position,
                                      s.thread)
                    for sid, s in self.states.items()},
            already_woven=dict(self.woven),
            horizon=horizon or self.horizon)

    def _install_plan(self, result: SolveResult,
                      based_on: Optional[int]) -> PlanInfo:
        version = (self.current_version or 0) + 1
        plan: Plan = result.plan or []
        info = PlanInfo(
            version=version,
            schedule=plan,
            by_beat={b: acts for b, acts in plan},
            start_beat=result.end_beat - len(plan) + 1 if plan else
                       self.last_executed_beat + 1,
            end_beat=result.end_beat,
            rows_from=self.rows_done,
            replace_count=result.replace_count,
            based_on=based_on)
        self.plans[version] = info
        self.current_version = version
        return info

    def current_plan(self) -> PlanInfo:
        if self.current_version is None:
            raise LoomError("会话没有可用计划")
        return self.plans[self.current_version]

    def _record_actions(self, data: List[dict]) -> List[Action]:
        if not isinstance(data, list):
            raise LoomError("动作必须是数组")
        return canonical_actions([action_from_json(a) for a in data])

    def _apply_recorded_beat(self, beat: int,
                             actions: List[Action]) -> None:
        """把一个已核对的拍作用到实况上（事实只从这里进入状态）。"""
        row = (self.pattern[self.rows_done]
               if self.rows_done < len(self.pattern) else None)
        outcome = apply_beat(self.fixture, self.states, actions, beat,
                             self.woven, required_row=row)
        self.states = outcome.states
        self.woven.update(outcome.woven)
        if outcome.moves:
            self.rows_done += 1

    # ------------------------------------------------------------ 下达 / 回执

    def dispatch(self) -> dict:
        if self.status != "active":
            raise LoomError(f"会话状态为 {self.status}，无法下达拍（需 active）")
        plan = self.current_plan()
        if plan.status != "active":
            raise LoomError(f"计划 v{plan.version} 状态为 {plan.status}，无法下达")
        nxt = self.last_executed_beat + 1
        if nxt not in plan.by_beat:
            raise LoomError("计划已无待下达拍")
        plan.dispatched.add(nxt)
        return {"plan_version": plan.version, "beat": nxt,
                "actions": [
                    {"shuttle": sid, "action": k,
                     **({"target": t} if k == "move" else {})}
                    for k, sid, t in plan.by_beat[nxt]]}

    def accept_receipt(self, payload: dict) -> dict:
        """受理一张逐拍实际回执（运行期，单拍）。"""
        version = int(payload.get("plan_version", self.current_version or 0))
        if version not in self.plans:
            raise LoomError(f"未知计划版本 v{version}")
        plan = self.plans[version]
        if "beat" not in payload or "actions" not in payload:
            raise LoomError("回执必须包含 beat 与 actions")
        beat = int(payload["beat"])
        actions = self._record_actions(payload["actions"])

        if version != self.current_version or plan.status != "active":
            # 迟到回执：针对已取消/已取代的计划
            note = (f"迟到回执：计划 v{version} 状态为 {plan.status}，"
                    f"确认前缀至拍 {plan.confirmed_prefix}")
            if beat <= plan.confirmed_prefix:
                note += "；该拍已在确认前缀内，拒绝重复受理"
            else:
                note += "；该拍超出确认前缀，拒绝受理"
            self.rejected_receipts.append(
                {"plan_version": version, "beat": beat, "reason": note})
            raise LoomError(note)

        if self.status != "active":
            raise LoomError(f"会话状态为 {self.status}，不受理运行期回执")
        if beat != self.last_executed_beat + 1:
            raise LoomError(
                f"回执拍号 {beat} 不是下一拍 {self.last_executed_beat + 1}")
        if beat not in plan.by_beat:
            raise LoomError(f"计划 v{version} 不含拍 {beat}")
        if canonical_actions(plan.by_beat[beat]) != actions:
            raise LoomError(
                f"拍 {beat} 回执与计划逐梭动作不吻合，拒绝受理")
        self._apply_recorded_beat(beat, actions)
        plan.executed.add(beat)
        self.executed_versions[beat] = version
        self.last_executed_beat = beat
        if beat == plan.end_beat and self.rows_done == len(self.pattern):
            plan.status = "complete"
            self.status = "completed"
        return {"accepted": True, "beat": beat,
                "last_executed_beat": self.last_executed_beat,
                "rows_done": self.rows_done}

    # ------------------------------------------------------------ 暂停

    def pause(self, payload: Optional[dict] = None) -> dict:
        payload = payload or {}
        record = payload.get("record")
        leb = payload.get("last_executed_beat")
        if record is None:
            # 无累计记录：仅在当前已受理前缀处暂停
            if leb is not None and int(leb) != self.last_executed_beat:
                raise LoomError(
                    "未提供累计记录时 last_executed_beat 必须与已受理前缀一致")
            self.status = "paused"
            return {"paused": True,
                    "last_executed_beat": self.last_executed_beat}

        if not isinstance(record, list) or not record:
            raise LoomError("暂停累计记录 record 必须是非空数组")
        if leb is None:
            raise LoomError("暂停必须给出 last_executed_beat")
        leb = int(leb)

        indexed: Dict[int, List[Action]] = {}
        for item in record:
            if "beat" not in item or "actions" not in item:
                raise LoomError("累计记录每项必须包含 beat 与 actions")
            b = int(item["beat"])
            if b in indexed:
                raise LoomError(f"累计记录中拍 {b} 重复")
            indexed[b] = self._record_actions(item["actions"])

        first_beat = 1
        expected = list(range(first_beat, leb + 1))
        if sorted(indexed) != expected:
            missing = sorted(set(expected) - set(indexed))
            extra = sorted(set(indexed) - set(expected))
            raise LoomError(
                f"累计记录必须完整覆盖拍 {first_beat}..{leb}；"
                f"缺少的拍 {missing} 不允许从计划猜测，多余拍 {extra}")
        if leb < self.last_executed_beat:
            raise LoomError(
                f"暂停末拍 {leb} 早于已受理前缀 {self.last_executed_beat}")

        # 逐拍核对：已受理拍须与历史计划逐拍吻合；新拍由累计记录补齐
        owned_version: Dict[int, int] = {}
        for b in expected:
            if b in self.executed_versions:
                ver = self.executed_versions[b]
                scheduled = self.plans[ver].by_beat.get(b)
            else:
                plan = self.current_plan()
                scheduled = plan.by_beat.get(b)
                ver = plan.version
            if scheduled is None:
                raise LoomError(
                    f"拍 {b} 在任何已确认计划中不存在，无法核对，拒绝暂停")
            if canonical_actions(scheduled) != indexed[b]:
                raise LoomError(
                    f"拍 {b} 累计实况与已受理计划逐梭动作不吻合，拒绝暂停")
            owned_version[b] = ver

        # 核对通过后，把缺少的拍依次兑现为实况
        before = self.last_executed_beat
        for b in expected:
            if b <= self.last_executed_beat:
                continue
            self._apply_recorded_beat(b, indexed[b])
            ver = owned_version[b]
            self.plans[ver].executed.add(b)
            self.executed_versions[b] = ver
        self.last_executed_beat = leb
        replayed = [b for b in expected if b > before]

        plan = self.current_plan()
        if leb >= plan.end_beat and self.rows_done == len(self.pattern):
            plan.status = "complete"
            self.status = "completed"
        else:
            self.status = "paused"
        return {"paused": True, "last_executed_beat": leb,
                "rows_done": self.rows_done,
                "replayed_from_record": replayed}

    # ------------------------------------------------------------ 换梭

    def swap_shuttle(self, payload: dict) -> dict:
        if self.status != "paused":
            raise LoomError("更换梭子前必须先暂停")
        if "position" not in payload:
            raise LoomError("必须给出取走梭子的实际位置 position")
        position = int(payload["position"])
        here = [sid for sid, st in self.states.items()
                if st.position == position]
        if not here:
            raise LoomError(f"位置 {position} 此刻没有梭子")
        sid = payload.get("shuttle")
        if sid is not None:
            sid = str(sid)
            if sid not in here:
                raise LoomError(f"梭 {sid} 此刻不在位置 {position}（该处：{here}）")
        elif len(here) > 1:
            raise LoomError(
                f"位置 {position} 有多把梭子 {here}，必须用 shuttle 指定取哪一把")
        else:
            sid = here[0]

        new = payload.get("new") or {}
        for f in ("color", "thread", "capacity"):
            if f not in new:
                raise LoomError(f"新梭定义缺少字段 {f}")
        capacity = int(new["capacity"])
        thread = int(new["thread"])
        if capacity < 0 or thread < 0 or thread > capacity:
            raise LoomError("新梭余线非法（需 0 <= thread <= capacity）")
        color = new["color"]
        if color is not None:
            color = str(color)

        spec = self.fixture.shuttles[sid]
        old = {"color": spec.color, "thread": spec.thread,
               "capacity": spec.capacity, "position": position}
        self.swap_log.append(SwapRecord(
            beat=self.last_executed_beat, position=position, shuttle=sid,
            old=old, new={"color": color, "thread": thread,
                          "capacity": capacity}))
        spec.color, spec.thread, spec.capacity = color, thread, capacity
        st = self.states[sid]
        self.states[sid] = ShuttleState(sid, color, st.position, thread)

        # 旧计划只在确认前缀内有效，未来动作作废，等待恢复规划
        plan = self.current_plan()
        if plan.status == "active":
            plan.status = "superseded"
            plan.confirmed_prefix = self.last_executed_beat
        return {"swapped": True, "shuttle": sid, "position": position,
                "old": old,
                "new": {"color": color, "thread": thread,
                        "capacity": capacity},
                "last_executed_beat": self.last_executed_beat}

    # ------------------------------------------------------------ 恢复规划

    def replan(self, payload: Optional[dict] = None) -> dict:
        payload = payload or {}
        if self.status != "paused":
            raise LoomError("仅暂停状态可做恢复规划")
        if self.rows_done >= len(self.pattern):
            raise LoomError("图样已全部织完，无需恢复规划")
        old = self.current_plan()
        horizon = payload.get("horizon", self.horizon)
        result = self._solve_from_here(
            horizon=int(horizon) if horizon is not None else None)
        if not result.feasible:
            raise InfeasibleError(result.blocker or {})

        if old.status == "active":
            old.status = "superseded"
            old.confirmed_prefix = self.last_executed_beat
        info = self._install_plan(result, based_on=old.version)

        # 重用前计划“还未发出”的同一动作（已发出=已 dispatch）
        reused: List[int] = []
        for b, acts in info.schedule:
            prev = old.by_beat.get(b)
            if (prev is not None and canonical_actions(prev) == acts
                    and b not in old.dispatched and b not in old.executed):
                info.reused_beats.add(b)
                reused.append(b)
        return {"plan_version": info.version,
                "based_on": old.version,
                "start_beat": info.start_beat,
                "end_beat": info.end_beat,
                "replace_count": info.replace_count,
                "reused_beats": reused,
                "plan": info.to_json()}

    def resume(self) -> dict:
        if self.status != "paused":
            raise LoomError(f"会话状态为 {self.status}，无法恢复")
        plan = self.current_plan()
        if plan.status != "active":
            raise LoomError("没有 active 的恢复计划，先做恢复规划")
        if plan.start_beat != self.last_executed_beat + 1:
            raise LoomError(
                f"恢复计划起始拍 {plan.start_beat} 必须是 "
                f"{self.last_executed_beat + 1}，已执行拍号不可再发")
        self.status = "active"
        return {"resumed": True, "plan_version": plan.version,
                "next_beat": plan.start_beat}

    def cancel_plan(self) -> dict:
        plan = self.current_plan()
        if plan.status == "active":
            plan.status = "cancelled"
            plan.confirmed_prefix = self.last_executed_beat
        self.status = "paused"
        return {"cancelled": True, "plan_version": plan.version,
                "confirmed_prefix": plan.confirmed_prefix}

    # ------------------------------------------------------------ 查询

    def progress(self) -> dict:
        plan = self.plans.get(self.current_version) if self.current_version else None
        return {
            "session_id": self.session_id,
            "status": self.status,
            "last_executed_beat": self.last_executed_beat,
            "rows_done": self.rows_done,
            "rows_total": len(self.pattern),
            "shuttles": [
                {"id": sid,
                 "color": self.states[sid].color,
                 "position": self.states[sid].position,
                 "thread": self.states[sid].thread,
                 "capacity": self.fixture.shuttles[sid].capacity}
                for sid in self.fixture.shuttle_order],
            "woven": [{"zone": z, "color": c}
                      for z, c in sorted(self.woven.items())],
            "current_plan_version": self.current_version,
            "current_plan": plan.to_json() if plan else None,
            "swap_log": [s.__dict__ for s in self.swap_log],
            "rejected_receipts": self.rejected_receipts,
        }

    def recovery(self) -> dict:
        plan = self.plans.get(self.current_version) if self.current_version else None
        return {
            "session_id": self.session_id,
            "status": self.status,
            "confirmed_prefix": self.last_executed_beat,
            "remaining_rows": self.pattern[self.rows_done:],
            "current_plan": plan.to_json() if plan else None,
            "reused_beats": sorted(plan.reused_beats) if plan else [],
            "swap_log": [s.__dict__ for s in self.swap_log],
            "rejected_late_receipts": self.rejected_receipts,
        }
