import json
import threading
import unittest
import urllib.request
from urllib.error import HTTPError

from loom.brute import brute_force, crosscheck_random
from loom.model import (LoomError, ShuttleState, apply_beat, parse_fixture,
                        parse_pattern)
from loom.server import make_server
from loom.session import InfeasibleError, Session
from loom.solver import solve


def fixture_two_shuttles():
    """主夹具：S1(R) 在 0 沿 0->1->2 走廊；S2(B) 在 3 经 G3 进 2。"""
    return parse_fixture({
        "shuttles": [
            {"id": "S1", "color": "R", "position": 0, "thread": 2,
             "capacity": 4},
            {"id": "S2", "color": "B", "position": 3, "thread": 2,
             "capacity": 4},
        ],
        "gates": [
            {"id": "G1", "shuttle": "S1", "src": 0, "dst": 1,
             "beats": [1, 2, 3, 4]},
            {"id": "G2", "shuttle": "S1", "src": 1, "dst": 2,
             "beats": [2, 3, 4]},
            {"id": "G3", "shuttle": "S2", "src": 3, "dst": 2,
             "beats": [1, 2, 3, 4]},
            {"id": "G4", "shuttle": "S2", "src": 2, "dst": 1,
             "beats": [3, 4]},
        ],
        "conflicts": [["G1", "G4"]],
    })


def open_fixture_json():
    """开放式两梭夹具（同色 R，可同拍汇聚到区 2；G2/G4 拍 2 不可用）。"""
    return {
        "shuttles": [
            {"id": "S1", "color": "R", "position": 0, "thread": 3,
             "capacity": 5},
            {"id": "S2", "color": "R", "position": 4, "thread": 3,
             "capacity": 5}],
        "gates": [
            {"id": "G1", "shuttle": "S1", "src": 0, "dst": 1,
             "beats": [1, 2, 3, 4]},
            {"id": "G2", "shuttle": "S1", "src": 1, "dst": 2,
             "beats": [3, 4]},
            {"id": "G3", "shuttle": "S2", "src": 4, "dst": 3,
             "beats": [1, 2, 3, 4]},
            {"id": "G4", "shuttle": "S2", "src": 3, "dst": 2,
             "beats": [3, 4]}],
        "conflicts": [["G1", "G4"]],
    }


OPEN_PATTERN = [[[1, "R"], [3, "R"]], [[2, "R"]]]


class TestApplyBeat(unittest.TestCase):
    def setUp(self):
        self.fx = fixture_two_shuttles()
        self.states = {
            "S1": ShuttleState("S1", "R", 0, 2),
            "S2": ShuttleState("S2", "B", 3, 2),
        }

    def test_legal_parallel_moves(self):
        out = apply_beat(
            self.fx, self.states,
            [("move", "S1", 1), ("move", "S2", 2)],
            1, {}, required_row=[(1, "R"), (2, "B")])
        self.assertEqual(out.states["S1"].position, 1)
        self.assertEqual(out.states["S1"].thread, 1)
        self.assertEqual(out.woven, {1: "R", 2: "B"})

    def test_gate_not_available_on_beat(self):
        with self.assertRaises(LoomError) as cm:
            apply_beat(self.fx, self.states,
                       [("move", "S2", 2), ("wait", "S1", None)],
                       5, {}, required_row=[(2, "B")])
        self.assertIn("不可用", str(cm.exception))

    def test_color_mismatch_rejected(self):
        with self.assertRaises(LoomError):
            apply_beat(self.fx, self.states,
                       [("move", "S1", 1), ("wait", "S2", None)],
                       1, {}, required_row=[(1, "B")])

    def test_no_thread_cannot_move(self):
        states = {"S1": ShuttleState("S1", "R", 0, 0),
                  "S2": ShuttleState("S2", "B", 3, 2)}
        with self.assertRaises(LoomError) as cm:
            apply_beat(self.fx, states,
                       [("move", "S1", 1), ("wait", "S2", None)],
                       1, {}, required_row=[(1, "R")])
        self.assertIn("余线为 0", str(cm.exception))

    def test_already_woven_rejected(self):
        with self.assertRaises(LoomError) as cm:
            apply_beat(self.fx, self.states,
                       [("move", "S1", 1), ("wait", "S2", None)],
                       1, {1: "R"}, required_row=[(1, "R")])
        self.assertIn("不可重复织入", str(cm.exception))

    def test_conflict_gate_pair_rejected_even_if_serializable(self):
        # 两条移动各自合法、目标也不撞区，但夹具列出同拍冲突对即拒绝
        # （即使物理上能串成同拍，也不能假装不冲突）
        fx = parse_fixture({
            "shuttles": [
                {"id": "A", "color": "R", "position": 0, "thread": 2,
                 "capacity": 4},
                {"id": "B", "color": "B", "position": 2, "thread": 2,
                 "capacity": 4}],
            "gates": [
                {"id": "gA", "shuttle": "A", "src": 0, "dst": 1,
                 "beats": [1]},
                {"id": "gB", "shuttle": "B", "src": 2, "dst": 3,
                 "beats": [1]}],
            "conflicts": [["gA", "gB"]],
        })
        states = {"A": ShuttleState("A", "R", 0, 2),
                  "B": ShuttleState("B", "B", 2, 2)}
        with self.assertRaises(LoomError) as cm:
            apply_beat(fx, states,
                       [("move", "A", 1), ("move", "B", 3)],
                       1, {}, required_row=[(1, "R"), (3, "B")])
        self.assertIn("同拍冲突对", str(cm.exception))

    def test_nonempty_swap_positions_rejected(self):
        fx = parse_fixture({
            "shuttles": [
                {"id": "A", "color": "R", "position": 0, "thread": 2,
                 "capacity": 4},
                {"id": "B", "color": "B", "position": 1, "thread": 2,
                 "capacity": 4}],
            "gates": [
                {"id": "gA", "shuttle": "A", "src": 0, "dst": 1,
                 "beats": [1]},
                {"id": "gB", "shuttle": "B", "src": 1, "dst": 0,
                 "beats": [1]}],
            "conflicts": [],
        })
        states = {"A": ShuttleState("A", "R", 0, 2),
                  "B": ShuttleState("B", "B", 1, 2)}
        with self.assertRaises(LoomError) as cm:
            apply_beat(fx, states,
                       [("move", "A", 1), ("move", "B", 0)],
                       1, {}, required_row=[(1, "R"), (0, "B")])
        self.assertIn("互换位置", str(cm.exception))

    def test_diff_color_same_zone_rejected(self):
        fx = parse_fixture({
            "shuttles": [
                {"id": "A", "color": "R", "position": 0, "thread": 2,
                 "capacity": 4},
                {"id": "B", "color": "B", "position": 2, "thread": 2,
                 "capacity": 4}],
            "gates": [
                {"id": "gA", "shuttle": "A", "src": 0, "dst": 1,
                 "beats": [1]},
                {"id": "gB", "shuttle": "B", "src": 2, "dst": 1,
                 "beats": [1]}],
            "conflicts": [],
        })
        states = {"A": ShuttleState("A", "R", 0, 2),
                  "B": ShuttleState("B", "B", 2, 2)}
        with self.assertRaises(LoomError) as cm:
            apply_beat(fx, states,
                       [("move", "A", 1), ("move", "B", 1)],
                       1, {}, required_row=[(1, "R")])
        self.assertIn("不同颜色同时进入", str(cm.exception))

    def test_same_color_same_zone_allowed_when_both_move(self):
        # 同色同区且两梭本拍都由移动进入：允许共同织入
        fx = parse_fixture({
            "shuttles": [
                {"id": "A", "color": "R", "position": 0, "thread": 2,
                 "capacity": 4},
                {"id": "B", "color": "R", "position": 2, "thread": 2,
                 "capacity": 4}],
            "gates": [
                {"id": "gA", "shuttle": "A", "src": 0, "dst": 1,
                 "beats": [1]},
                {"id": "gB", "shuttle": "B", "src": 2, "dst": 1,
                 "beats": [1]}],
            "conflicts": [],
        })
        states = {"A": ShuttleState("A", "R", 0, 2),
                  "B": ShuttleState("B", "R", 2, 2)}
        out = apply_beat(fx, states,
                         [("move", "A", 1), ("move", "B", 1)],
                         1, {}, required_row=[(1, "R")])
        self.assertEqual(out.woven, {1: "R"})
        self.assertEqual(out.states["A"].position, 1)
        self.assertEqual(out.states["B"].position, 1)

    def test_stationary_nonempty_cannot_be_entered(self):
        # A 静止停在区 1（非空），B 移动进入区 1：静止占位禁止被进入
        fx = parse_fixture({
            "shuttles": [
                {"id": "A", "color": "R", "position": 1, "thread": 2,
                 "capacity": 4},
                {"id": "B", "color": "R", "position": 2, "thread": 2,
                 "capacity": 4}],
            "gates": [
                {"id": "gB", "shuttle": "B", "src": 2, "dst": 1,
                 "beats": [1]}],
            "conflicts": [],
        })
        states = {"A": ShuttleState("A", "R", 1, 2),
                  "B": ShuttleState("B", "R", 2, 2)}
        with self.assertRaises(LoomError) as cm:
            apply_beat(fx, states,
                       [("wait", "A", None), ("move", "B", 1)],
                       1, {}, required_row=[(1, "R")])
        self.assertIn("静止占位", str(cm.exception))

    def test_replace_overwrites_thread_and_restores_capacity(self):
        states = {"S1": ShuttleState("S1", "R", 0, 0),
                  "S2": ShuttleState("S2", "B", 3, 2)}
        out = apply_beat(self.fx, states,
                         [("replace", "S1", None), ("wait", "S2", None)],
                         1, {})
        self.assertEqual(out.states["S1"].thread, 4)
        self.assertEqual(out.states["S1"].color, "R")
        self.assertEqual(out.moves, [])


class TestSolver(unittest.TestCase):
    def test_open_fixture_plan_contains_full_wait_beat(self):
        fx = parse_fixture(open_fixture_json())
        pattern = parse_pattern(OPEN_PATTERN)
        res = solve(fx, pattern)
        self.assertTrue(res.feasible, res.blocker)
        self.assertEqual(res.replace_count, 0)
        beats = [b for b, _ in res.plan]
        # G2/G4 拍2 不可用，最少 3 拍；其中恰有一个整拍空等（字典序下空等尽量靠前）
        self.assertEqual(beats, [1, 2, 3])
        wait_beats = [b for b, acts in res.plan
                      if all(a[0] == "wait" for a in acts)]
        self.assertEqual(len(wait_beats), 1)
        # 末拍只需一把梭织入区 2 即满足该行；字典序空等 < 移动，
        # 故 S1 空等、S2 移动（同样 0 换线、3 拍下的字典序最优）
        last = {a[1]: (a[0], a[2]) for a in res.plan[-1][1]}
        self.assertEqual(last, {"S1": ("wait", None),
                                "S2": ("move", 2)})
        # 汇聚方案（两梭同色同区都移动）本身合法，作为对照
        from loom.model import initial_states
        fx2 = parse_fixture(open_fixture_json())
        pre = apply_beat(fx2, initial_states(fx2),
                         [("wait", "S1", None), ("wait", "S2", None)],
                         1, {})
        pre = apply_beat(fx2, pre.states,
                         [("move", "S1", 1), ("move", "S2", 3)],
                         2, {}, required_row=pattern[0])
        conv = apply_beat(fx2, pre.states,
                          [("move", "S1", 2), ("move", "S2", 2)],
                          3, {1: "R", 3: "R"}, required_row=pattern[1])
        self.assertEqual(conv.woven, {2: "R"})

    def test_unsat_returns_blocker(self):
        fx = parse_fixture({
            "shuttles": [
                {"id": "S1", "color": "R", "position": 0, "thread": 1,
                 "capacity": 2}],
            "gates": [
                {"id": "G1", "shuttle": "S1", "src": 0, "dst": 1,
                 "beats": [1, 2, 3]},
                {"id": "G2", "shuttle": "S1", "src": 1, "dst": 2,
                 "beats": [2, 3]}],
            "conflicts": [],
        })
        # 两行、每次移动耗 1 单位线，总余线 1 且容量 2 -> 必须换一次线
        pattern = parse_pattern([[[1, "R"]], [[2, "R"]]])
        res = solve(fx, pattern)
        self.assertTrue(res.feasible)
        self.assertEqual(res.replace_count, 1)
        # 拍1 移动（余线归零），拍2 换线，拍3 移动；换线次数最少是首要目标
        self.assertEqual([b for b, _ in res.plan], [1, 2, 3])

        # 容量 0 且余线 0 -> 无解并给阻塞位置
        fx2 = parse_fixture({
            "shuttles": [
                {"id": "S1", "color": "R", "position": 0, "thread": 0,
                 "capacity": 0}],
            "gates": [{"id": "G1", "shuttle": "S1", "src": 0, "dst": 1,
                       "beats": [1, 2]}],
            "conflicts": [],
        })
        res2 = solve(fx2, parse_pattern([[[1, "R"]]]))
        self.assertFalse(res2.feasible)
        self.assertEqual(res2.blocker["zone"], 1)
        self.assertTrue(
            any("容量为 0" in e["reason"]
                for e in res2.blocker["shuttle_report"]))

    def test_min_replaces_before_min_beats(self):
        # 单梭两格、余线恰好 2：存在全程不换线的拍序列，
        # 换线次数最少优先，故解为 0 次换线。
        fx = parse_fixture({
            "shuttles": [
                {"id": "S1", "color": "R", "position": 0, "thread": 2,
                 "capacity": 3}],
            "gates": [
                {"id": "G1", "shuttle": "S1", "src": 0, "dst": 1,
                 "beats": [1, 2, 3]},
                {"id": "G2", "shuttle": "S1", "src": 1, "dst": 2,
                 "beats": [2, 3]}],
            "conflicts": [],
        })
        pattern = parse_pattern([[[1, "R"]], [[2, "R"]]])
        res = solve(fx, pattern)
        self.assertTrue(res.feasible, res.blocker)
        self.assertEqual(res.replace_count, 0)
        self.assertEqual([b for b, _ in res.plan], [1, 2])
        self.assertTrue(all(a[0] != "replace"
                            for _, acts in res.plan for a in acts))

    def test_lex_tie_break_action_order(self):
        # 同格可由两把同色梭同拍织入，指标完全相同；
        # 字典序下按梭 ID 排序，空等(0) < 移动(2)，故 ID 小的 A 空等、B 移动
        fx = parse_fixture({
            "shuttles": [
                {"id": "A", "color": "R", "position": 0, "thread": 5,
                 "capacity": 5},
                {"id": "B", "color": "R", "position": 2, "thread": 5,
                 "capacity": 5}],
            "gates": [
                {"id": "gA", "shuttle": "A", "src": 0, "dst": 1,
                 "beats": [1]},
                {"id": "gB", "shuttle": "B", "src": 2, "dst": 1,
                 "beats": [1]}],
            "conflicts": [],
        })
        res = solve(fx, parse_pattern([[[1, "R"]]]))
        self.assertTrue(res.feasible, res.blocker)
        self.assertEqual(res.replace_count, 0)
        kinds = {a[1]: a[0] for a in res.plan[0][1]}
        self.assertEqual(kinds, {"A": "wait", "B": "move"})

    def test_tie_break_target_ascending(self):
        from loom.model import action_sort_key
        # 同为 move：目标编号小者字典序优先；空等 < 换线 < 移动
        self.assertTrue(
            action_sort_key(("move", "S1", 1))
            < action_sort_key(("move", "S1", 2)))
        self.assertTrue(
            action_sort_key(("wait", "S1", None))
            < action_sort_key(("replace", "S1", None))
            < action_sort_key(("move", "S1", 0)))

        # 端到端：区 1 有两条同色同指标路径（0->1 或 0->2->1），
        # 字典序下拍1 先选目标更小的直达门
        fx = parse_fixture({
            "shuttles": [
                {"id": "S1", "color": "R", "position": 0, "thread": 5,
                 "capacity": 5}],
            "gates": [
                {"id": "G1", "shuttle": "S1", "src": 0, "dst": 1,
                 "beats": [1, 2]},
                {"id": "G2", "shuttle": "S1", "src": 0, "dst": 2,
                 "beats": [1]},
                {"id": "G3", "shuttle": "S1", "src": 2, "dst": 1,
                 "beats": [2]}],
            "conflicts": [],
        })
        res = solve(fx, parse_pattern([[[1, "R"]]]))
        self.assertTrue(res.feasible, res.blocker)
        self.assertEqual([b for b, _ in res.plan], [1])
        first_moves = [a for a in res.plan[0][1] if a[0] == "move"]
        self.assertEqual(first_moves[0][2], 1)


class TestBruteCrosscheck(unittest.TestCase):
    def test_handcrafted_cases_match(self):
        fx = parse_fixture(open_fixture_json())
        pattern = parse_pattern(OPEN_PATTERN)
        ok, detail = brute_force(fx, pattern)
        self.assertTrue(ok, detail)

    def test_random_crosscheck(self):
        report = crosscheck_random(iterations=150, seed=42)
        self.assertTrue(report["passed"],
                        json.dumps(report["mismatches"][:1],
                                   ensure_ascii=False))
        self.assertGreaterEqual(report["checked"], 100)


class TestSessionLifecycle(unittest.TestCase):
    def _make(self, sess_id="t1"):
        return Session(sess_id, open_fixture_json(), OPEN_PATTERN)

    def test_dispatch_is_not_execution(self):
        sess = self._make()
        d = sess.dispatch()
        self.assertEqual(d["beat"], 1)
        prog = sess.progress()
        self.assertEqual(prog["last_executed_beat"], 0)
        self.assertIn(1, sess.current_plan().dispatched)

    def test_receipt_advances_and_completes(self):
        sess = self._make()
        plan = sess.current_plan()
        for beat, acts in plan.schedule:
            sess.dispatch()
            r = sess.accept_receipt(
                {"plan_version": plan.version, "beat": beat,
                 "actions": [
                     {"shuttle": sid, "action": k,
                      **({"target": t} if k == "move" else {})}
                     for k, sid, t in acts]})
            self.assertTrue(r["accepted"])
        self.assertEqual(sess.status, "completed")
        self.assertEqual(sess.rows_done, 2)

    def test_mismatched_receipt_rejected(self):
        sess = self._make()
        sess.dispatch()
        planned = [
            {"shuttle": sid, "action": k,
             **({"target": t} if k == "move" else {})}
            for k, sid, t in sess.current_plan().by_beat[1]]
        # 把计划里第一把梭的动作篡改成相反类型，必须被拒
        tampered = [dict(a) for a in planned]
        first = tampered[0]
        first["action"] = ("move" if first["action"] != "move" else "wait")
        if first["action"] == "move":
            first["target"] = 2
        with self.assertRaises(LoomError):
            sess.accept_receipt(
                {"plan_version": sess.current_version, "beat": 1,
                 "actions": tampered})
        # 被拒绝后实况不变
        self.assertEqual(sess.last_executed_beat, 0)

    def test_pause_missing_beats_filled_from_record_only(self):
        sess = self._make()
        plan = sess.current_plan()
        # 未下达任何拍，直接带完整累计记录暂停到拍 2
        record = []
        for beat, acts in plan.schedule:
            if beat > 2:
                break
            record.append({"beat": beat, "actions": [
                {"shuttle": sid, "action": k,
                 **({"target": t} if k == "move" else {})}
                for k, sid, t in acts]})
        out = sess.pause({"last_executed_beat": 2, "record": record})
        self.assertEqual(out["last_executed_beat"], 2)
        self.assertEqual(sess.last_executed_beat, 2)
        self.assertEqual(sess.rows_done, 1)  # 拍2 是整拍空等
        self.assertEqual(sess.status, "paused")

    def test_pause_rejects_inconsistent_record(self):
        sess = self._make()
        sess.dispatch()
        good = [{"shuttle": sid, "action": k,
                 **({"target": t} if k == "move" else {})}
                for k, sid, t in sess.current_plan().by_beat[1]]
        sess.accept_receipt(
            {"plan_version": sess.current_version, "beat": 1,
             "actions": good})
        # 拍2 计划是整拍空等；故意篡改成移动，必须被拒绝
        bad_record = [
            {"beat": 1, "actions": good},
            {"beat": 2, "actions": [
                {"shuttle": "S1", "action": "move", "target": 2},
                {"shuttle": "S2", "action": "wait"}]},
        ]
        with self.assertRaises(LoomError) as cm:
            sess.pause({"last_executed_beat": 2, "record": bad_record})
        self.assertIn("不吻合", str(cm.exception))
        self.assertEqual(sess.status, "active")

    def test_pause_rejects_guess_when_record_gappy(self):
        sess = self._make()
        plan = sess.current_plan()
        record = [{"beat": 2, "actions": [
            {"shuttle": sid, "action": k,
             **({"target": t} if k == "move" else {})}
            for k, sid, t in plan.by_beat[2]]}]
        with self.assertRaises(LoomError) as cm:
            sess.pause({"last_executed_beat": 2, "record": record})
        self.assertIn("完整覆盖", str(cm.exception))

    def test_pause_rejects_record_contradicting_accepted_beat(self):
        sess = self._make()
        plan = sess.current_plan()
        sess.dispatch()
        good = [{"shuttle": sid, "action": k,
                 **({"target": t} if k == "move" else {})}
                for k, sid, t in plan.by_beat[1]]
        sess.accept_receipt(
            {"plan_version": plan.version, "beat": 1, "actions": good})
        # 累计记录里拍1 与已受理事实不同 -> 拒绝，且实况回滚不变
        tampered = [dict(a) for a in good]
        tampered[0]["action"] = (
            "move" if tampered[0]["action"] != "move" else "wait")
        if tampered[0]["action"] == "move":
            tampered[0]["target"] = 2
        record = [{"beat": 1, "actions": tampered}]
        with self.assertRaises(LoomError) as cm:
            sess.pause({"last_executed_beat": 1, "record": record})
        self.assertIn("不吻合", str(cm.exception))
        self.assertEqual(sess.status, "active")
        self.assertEqual(sess.last_executed_beat, 1)

    def test_dispatched_but_unreceipted_beat_not_reused(self):
        sess = self._make()
        plan = sess.current_plan()
        # 把拍1、拍2 都下达，但只回执拍1；随后暂停
        sess.dispatch()
        good1 = [{"shuttle": sid, "action": k,
                  **({"target": t} if k == "move" else {})}
                 for k, sid, t in plan.by_beat[1]]
        sess.accept_receipt(
            {"plan_version": plan.version, "beat": 1, "actions": good1})
        sess.dispatch()  # 拍2 已发出但无回执
        self.assertIn(2, plan.dispatched)
        sess.pause()  # 无记录：停在已受理前缀拍1
        out = sess.replan()
        new_plan = sess.plans[out["plan_version"]]
        # 已发出的拍2 即使动作相同也不允许标记为重用
        self.assertNotIn(2, new_plan.reused_beats)
        for b in new_plan.reused_beats:
            self.assertNotIn(b, plan.dispatched)

    def test_swap_requires_pause_and_uses_actual_position(self):
        sess = self._make()
        with self.assertRaises(LoomError):
            sess.swap_shuttle({"position": 0,
                               "new": {"color": "R", "thread": 4,
                                       "capacity": 4}})
        sess.pause()
        # 此刻 S1 在位置 0
        out = sess.swap_shuttle(
            {"position": 0,
             "new": {"color": "G", "thread": 3, "capacity": 3}})
        self.assertEqual(out["shuttle"], "S1")
        self.assertEqual(sess.states["S1"].color, "G")
        self.assertEqual(sess.fixture.shuttles["S1"].capacity, 3)
        self.assertEqual(sess.current_plan().status, "superseded")

    def test_replan_reuses_undispatched_identical_actions(self):
        sess = self._make()
        plan = sess.current_plan()
        # 暂停在拍1（由累计记录补齐），之后重规划
        record = [{"beat": 1, "actions": [
            {"shuttle": sid, "action": k,
             **({"target": t} if k == "move" else {})}
            for k, sid, t in plan.by_beat[1]]}]
        sess.pause({"last_executed_beat": 1, "record": record})
        out = sess.replan()
        new_plan = sess.plans[out["plan_version"]]
        # 新计划不能再发已执行拍号
        self.assertEqual(new_plan.start_beat, 2)
        self.assertTrue(all(b > 1 for b, _ in new_plan.schedule))
        # 与旧计划完全相同且从未发出的拍可重用
        for b in new_plan.reused_beats:
            self.assertNotIn(b, plan.dispatched)
            self.assertEqual(new_plan.by_beat[b], plan.by_beat[b])
        sess.resume()
        self.assertEqual(sess.status, "active")

    def test_late_receipt_for_cancelled_plan_rejected(self):
        sess = self._make()
        old_version = sess.current_version
        sess.pause()
        sess.cancel_plan()
        with self.assertRaises(LoomError) as cm:
            sess.accept_receipt(
                {"plan_version": old_version, "beat": 5,
                 "actions": [{"shuttle": "S1", "action": "wait"},
                             {"shuttle": "S2", "action": "wait"}]})
        self.assertIn("迟到回执", str(cm.exception))
        self.assertEqual(len(sess.rejected_receipts), 1)

    def test_replan_unsat_keeps_paused_with_blocker(self):
        sess = self._make()
        sess.pause()
        # 换成完全不匹配图样颜色的梭子
        sess.swap_shuttle(
            {"position": 0,
             "new": {"color": "X", "thread": 4, "capacity": 4}})
        sess.swap_shuttle(
            {"position": 4,
             "new": {"color": "Y", "thread": 4, "capacity": 4}})
        with self.assertRaises(InfeasibleError) as cm:
            sess.replan()
        self.assertIn("blocker", cm.exception.__dict__)
        self.assertEqual(sess.status, "paused")


class TestHTTPSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = make_server("127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def _req(self, method: str, path: str, body=None):
        data = json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data,
            headers={"Content-Type": "application/json"}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_full_flow_over_http(self):
        st, body = self._req("GET", "/health")
        self.assertEqual(st, 200)

        st, body = self._req("POST", "/sessions", {
            "id": "http1", "fixture": open_fixture_json(),
            "pattern": OPEN_PATTERN})
        self.assertEqual(st, 201, body)
        sid = body["session_id"]

        st, body = self._req("POST", f"/sessions/{sid}/dispatch")
        self.assertEqual(st, 200)
        beat1 = body

        st, body = self._req("POST", f"/sessions/{sid}/receipts", {
            "plan_version": beat1["plan_version"], "beat": 1,
            "actions": beat1["actions"]})
        self.assertEqual(st, 200, body)

        st, body = self._req("POST", f"/sessions/{sid}/pause", {})
        self.assertEqual(st, 200)
        self.assertEqual(body["last_executed_beat"], 1)

        st, body = self._req("POST", f"/sessions/{sid}/replan")
        self.assertEqual(st, 200, body)

        st, body = self._req("POST", f"/sessions/{sid}/resume")
        self.assertEqual(st, 200)

        st, body = self._req("GET", f"/sessions/{sid}/progress")
        self.assertEqual(st, 200)
        self.assertEqual(body["last_executed_beat"], 1)

        st, body = self._req("GET", f"/sessions/{sid}/recovery")
        self.assertEqual(st, 200)
        self.assertIn("remaining_rows", body)

        st, body = self._req("POST", "/crosscheck",
                             {"iterations": 60, "seed": 7})
        self.assertEqual(st, 200, body)
        self.assertTrue(body["passed"])

    def test_solve_endpoint_unsat_422(self):
        fx = {"shuttles": [
                  {"id": "S1", "color": "R", "position": 0, "thread": 0,
                   "capacity": 0}],
              "gates": [{"id": "G1", "shuttle": "S1", "src": 0, "dst": 1,
                         "beats": [1]}],
              "conflicts": []}
        st, body = self._req("POST", "/solve",
                             {"fixture": fx, "pattern": [[[1, "R"]]]})
        self.assertEqual(st, 422)
        self.assertIn("blocker", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
