"""裁样业务测试：登记校验、补排最优与字典序、领单/报告幂等、
报疵三条分支与领单-报疵并发先后、HTTP 争抢、重启恢复、可复跑示例。

运行：
    PYTHONPATH=. python3 -m unittest tests.test_cutting -v
"""
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError

from loom.cutting import (CutError, CuttingService, find_placements,
                          pack_max_lex)
from loom.server import make_server

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------- 辅助

def fake_session(sid="S1", zones=None, color="R", status="completed"):
    if zones is None:
        zones = list(range(1, 37))
    return types.SimpleNamespace(
        session_id=sid, status=status, woven={z: color for z in zones})


def rect_grid(rows, cols, start=1):
    """把区域编号 start..start+rows*cols-1 铺成 rows x cols 矩形格图。"""
    return [[start + r * cols + c for c in range(cols)]
            for r in range(rows)]


class Client:
    def __init__(self, port):
        self.base = f"http://127.0.0.1:{port}"

    def req(self, method, path, body=None):
        data = json.dumps(body if body is not None else {}).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data,
            headers={"Content-Type": "application/json"}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class ServerCtx:
    """在随机端口起一个裁样 HTTP 服务；data_dir 给定时启用落盘。"""

    def __init__(self, data_dir=None):
        self.data_dir = data_dir
        self.httpd = None
        self.thread = None
        self.port = None

    def __enter__(self):
        self.httpd = make_server("127.0.0.1", 0, data_dir=self.data_dir)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


CHAIN_N = 12


def chain_fixture(n=CHAIN_N):
    return {
        "shuttles": [{"id": "S1", "color": "R", "position": 0,
                      "thread": n + 2, "capacity": n + 2}],
        "gates": [{"id": f"G{i}", "shuttle": "S1", "src": i - 1, "dst": i,
                   "beats": list(range(1, n + 1))}
                  for i in range(1, n + 1)],
        "conflicts": [],
    }


def chain_pattern(n=CHAIN_N):
    return [[[i, "R"]] for i in range(1, n + 1)]


def complete_chain_session(cli, sid, n=CHAIN_N):
    """通过 HTTP 把一条单梭链会话跑到 completed。"""
    st, body = cli.req("POST", "/sessions", {
        "id": sid, "fixture": chain_fixture(n), "pattern": chain_pattern(n)})
    assert st == 201, body
    for _ in range(n):
        st, dispatch = cli.req("POST", f"/sessions/{sid}/dispatch")
        assert st == 200, dispatch
        st, receipt = cli.req(
            "POST", f"/sessions/{sid}/receipts",
            {"plan_version": dispatch["plan_version"],
             "beat": dispatch["beat"], "actions": dispatch["actions"]})
        assert st == 200, receipt
    st, prog = cli.req("GET", f"/sessions/{sid}/progress")
    assert st == 200 and prog["status"] == "completed", prog
    return prog


def arrange_first(svc, order_id):
    res = svc.arrange(order_id)
    return res["items"][0]


# ---------------------------------------------------------------- 登记

class TestRegistration(unittest.TestCase):
    def test_register_snapshots_grid_and_session_colors(self):
        svc = CuttingService()
        sess = fake_session("S1", zones=[1, 2, 3, 4], color="B")
        grid = [[1, 2], [3, 4]]
        roll = svc.register_roll(sess, grid, roll_id="R1")
        self.assertEqual((roll.rows, roll.cols), (2, 2))
        self.assertEqual(roll.colors, {1: "B", 2: "B", 3: "B", 4: "B"})
        view = svc.roll_detail("R1")
        self.assertEqual(view["colors"], {"1": "B", "2": "B", "3": "B",
                                          "4": "B"})
        # 登记后布卷独立于会话：会话实况被改动不影响布卷快照
        sess.woven[1] = "X"
        self.assertEqual(svc.roll_detail("R1")["colors"]["1"], "B")

    def test_grid_must_cover_every_woven_region_exactly_once(self):
        svc = CuttingService()
        sess = fake_session("S1", zones=[1, 2, 3])
        # 缺少区域 3
        with self.assertRaises(CutError) as cm:
            svc.register_roll(sess, [[1, 2]], roll_id="R")
        self.assertEqual(cm.exception.status, 400)
        self.assertIn("缺少区域", str(cm.exception))

        # 区域 2 出现两次
        with self.assertRaises(CutError) as cm:
            svc.register_roll(sess, [[1, 2], [2, None]], roll_id="R")
        self.assertIn("出现多次", str(cm.exception))

        # 引用会话中不存在的区域
        with self.assertRaises(CutError) as cm:
            svc.register_roll(sess, [[1, 2], [3, 9]], roll_id="R")
        self.assertIn("不在会话", str(cm.exception))

        # 矩形校验
        with self.assertRaises(CutError):
            svc.register_roll(sess, [[1, 2], [3]], roll_id="R")
        with self.assertRaises(CutError):
            svc.register_roll(sess, [], roll_id="R")

    def test_requires_completed_session_and_one_roll_per_session(self):
        svc = CuttingService()
        running = fake_session("S-RUN", status="active")
        with self.assertRaises(CutError) as cm:
            svc.register_roll(running, rect_grid(1, 3), roll_id="R")
        self.assertIn("completed", str(cm.exception))

        done = fake_session("S1", zones=[1, 2, 3])
        svc.register_roll(done, [[1, 2, 3]], roll_id="R1")
        with self.assertRaises(CutError) as cm:
            svc.register_roll(done, [[1, 2, 3]], roll_id="R2")
        self.assertEqual(cm.exception.status, 409)
        self.assertIn("只能登记一卷", str(cm.exception))

        # 布卷 ID 重复
        other = fake_session("S2", zones=[1, 2, 3])
        with self.assertRaises(CutError) as cm:
            svc.register_roll(other, [[1, 2, 3]], roll_id="R1")
        self.assertEqual(cm.exception.status, 409)

    def test_null_cells_are_clothless_and_allowed(self):
        svc = CuttingService()
        sess = fake_session("S1", zones=[1, 2])
        roll = svc.register_roll(
            sess, [[1, None], [None, 2]], roll_id="R")
        self.assertEqual(roll.grid, [[1, None], [None, 2]])
        self.assertEqual(svc.roll_detail("R")["woven_regions"], [1, 2])


# ---------------------------------------------------------------- 补排

class TestArrangement(unittest.TestCase):
    def _world_6x6(self, data_dir=None):
        svc = CuttingService(data_dir=data_dir)
        sess = fake_session("S6")  # 36 个 R 区域
        svc.register_roll(sess, rect_grid(6, 6), roll_id="ROLL-1")
        return svc

    def test_inner_color_cell_match_and_margin_included_in_range(self):
        svc = self._world_6x6()
        svc.create_order([{"pattern": [["R"]], "margin": 1}],
                        order_id="O")
        res = svc.arrange("O")
        item = res["items"][0]
        self.assertEqual(item["state"], "reserved")
        rng = item["range"]
        self.assertEqual((rng["row0"], rng["col0"], rng["row1"], rng["col1"]),
                         (0, 0, 2, 2))  # 内芯 1x1 + 四周 1 -> 3x3
        self.assertEqual(item["inner"],
                         {"roll_id": "ROLL-1", "row0": 1, "col0": 1,
                          "row1": 1, "col1": 1})

    def test_color_mismatch_blocks_placement(self):
        svc = CuttingService()
        # 2x2 格图，颜色快照只有 R
        sess = fake_session("S1", zones=[1, 2, 3, 4], color="R")
        svc.register_roll(sess, [[1, 2], [3, 4]], roll_id="R")
        svc.create_order([{"pattern": [["B"]], "margin": 0}], order_id="O")
        res = svc.arrange("O")
        self.assertEqual(res["items"][0]["state"], "missing")
        self.assertIn("颜色", res["items"][0]["reason"])

        # 多格内芯逐格比色：一处不符即整落點无效
        svc.create_order([{"pattern": [["R", "R"], ["R", "B"]], "margin": 0}],
                         order_id="O2")
        res2 = svc.arrange("O2")
        self.assertEqual(res2["items"][0]["state"], "missing")

    def test_direction_is_fixed_no_rotation(self):
        svc = CuttingService()
        # 3x2 布格：左列区域颜色 R，右列颜色 B（按区域快照颜色）
        sess = types.SimpleNamespace(
            session_id="S1", status="completed",
            woven={1: "R", 2: "B", 3: "R", 4: "B", 5: "R", 6: "B"})
        svc.register_roll(sess, [[1, 2], [3, 4], [5, 6]], roll_id="R")
        # 内芯 2 行 1 列要求 [R, B]：方向固定 -> 可落在第 0 列? 第0列是 R,R
        # 落在第 1 列（B,B）也不符；而 [R;B] 竖图在任何列都不匹配。
        svc.create_order([{"pattern": [["R"], ["B"]], "margin": 0}],
                         order_id="Ov")
        self.assertEqual(svc.arrange("Ov")["items"][0]["state"], "missing")
        # 横图 [R, B] 可落在第 0 行（区域 1=R,2=B）
        svc.create_order([{"pattern": [["R", "B"]], "margin": 0}],
                         order_id="Oh")
        item = svc.arrange("Oh")["items"][0]
        self.assertEqual(item["state"], "reserved")
        self.assertEqual((item["range"]["row0"], item["range"]["col0"]),
                         (0, 0))

    def test_lex_tie_break_order_and_keys(self):
        svc = self._world_6x6()
        svc.create_order([
            {"name": "A", "pattern": [["R"]], "margin": 1},
            {"name": "B", "pattern": [["R", "R"], ["R", "R"]], "margin": 0},
        ], order_id="O")
        res = svc.arrange("O")
        a, b = res["items"]
        # A 取字典序最小落点 (0,0)-(2,2)；B 在不重叠前提下最小为 (0,3)-(1,4)
        self.assertEqual((a["range"]["row0"], a["range"]["col0"],
                          a["range"]["row1"], a["range"]["col1"]),
                         (0, 0, 2, 2))
        self.assertEqual((b["range"]["row0"], b["range"]["col0"],
                          b["range"]["row1"], b["range"]["col1"]),
                         (0, 3, 1, 4))
        self.assertEqual(res["arrange"]["max_simultaneous"], 2)

    def test_max_count_then_lex_with_missing_after_any_placement(self):
        # 3x3 布卷：两件 3x3 样片（margin1+1x1）只能排 1 件；
        # 订单顺序中第 0 件优先占 (0,0)，第 1 件缺份。
        svc = CuttingService()
        svc.register_roll(fake_session("S1", zones=list(range(1, 10))),
                          rect_grid(3, 3), roll_id="R")
        svc.create_order([
            {"pattern": [["R"]], "margin": 1},
            {"pattern": [["R"]], "margin": 1},
        ], order_id="O")
        res = svc.arrange("O")
        self.assertEqual(res["arrange"]["max_simultaneous"], 1)
        self.assertEqual(res["items"][0]["state"], "reserved")
        self.assertEqual(res["items"][1]["state"], "missing")
        self.assertIn("最多 1 份", res["items"][1]["reason"])

        # 单元级验证 packer：两件竞争同一格 -> K=1，顺序优先件取最小键
        from loom.cutting import Placement
        only_cell = Placement("R", 0, 0, 0, 0, mask=1)
        k, dec = pack_max_lex([[only_cell], [only_cell]], {"R": 0})
        self.assertEqual(k, 1)
        self.assertEqual(dec[0].key, ("R", 0, 0))
        self.assertIsNone(dec[1])

        # 两件各有 (0,0) 与 (1,0) 两个单格落点（位 1 / 位 2）：
        # K=2 时字典序向量最小为两件各取最小键且错开 -> [p00, p10]
        p00 = Placement("R", 0, 0, 0, 0, mask=1)
        p10 = Placement("R", 1, 0, 1, 0, mask=2)
        k2, dec2 = pack_max_lex([[p00, p10], [p00, p10]], {"R": 0})
        self.assertEqual(k2, 2)
        self.assertEqual([p.key for p in dec2], [("R", 0, 0), ("R", 1, 0)])

        # 第 2 件只能占 (0,0)：第 0 件若取最小键 (0,0) 则总份数只有 1，
        # 主目标最大份数优先 -> 第 0 件改取 (1,0)，第 2 件取 (0,0)
        k3, dec3 = pack_max_lex([[p00, p10], [p00]], {"R": 0})
        self.assertEqual(k3, 2)
        self.assertEqual([p.key for p in dec3], [("R", 1, 0), ("R", 0, 0)])

    def test_cross_roll_placement_sorted_by_roll_id(self):
        svc = CuttingService()
        # 两卷都只有 2x2 且颜色匹配一件 1x1 margin0 样片；
        # 补排只有一件 -> 落点必须选布卷 ID 字典序小的 ROLL-A。
        svc.register_roll(fake_session("SA", zones=[1, 2, 3, 4]),
                          rect_grid(2, 2), roll_id="ROLL-A")
        svc.register_roll(fake_session("SB", zones=[1, 2, 3, 4]),
                          rect_grid(2, 2), roll_id="ROLL-B")
        svc.create_order([{"pattern": [["R"]], "margin": 0}], order_id="O")
        item = svc.arrange("O")["items"][0]
        self.assertEqual(item["range"]["roll_id"], "ROLL-A")
        self.assertEqual((item["range"]["row0"], item["range"]["col0"]),
                         (0, 0))

    def test_arrange_avoids_defects_cuts_and_other_orders(self):
        svc = self._world_6x6()
        # 先让订单 O1 占掉左上角 3x3（A 件）
        svc.create_order([{"pattern": [["R"]], "margin": 1}], order_id="O1")
        o1 = svc.arrange("O1")["items"][0]
        self.assertEqual(o1["range"]["row0"], 0)
        # 另一订单 O2 的同款样片必须避开 O1 的占用
        svc.create_order([{"pattern": [["R"]], "margin": 1}], order_id="O2")
        o2 = svc.arrange("O2")["items"][0]
        self.assertEqual(o2["state"], "reserved")
        r = o2["range"]
        # 不得与 O1 的 (0,0)-(2,2) 相交
        self.assertTrue(r["row0"] > 2 or r["col0"] > 2
                        or r["row1"] < 0 or r["col1"] < 0)
        # 报疵封住 O2 落点后，O3 只能去更远位置或缺份
        svc.add_defect("ROLL-1", {"row0": r["row0"], "col0": r["col0"],
                                   "row1": r["row1"], "col1": r["col1"]})
        svc.create_order([{"pattern": [["R"]], "margin": 1}], order_id="O3")
        o3 = svc.arrange("O3")["items"][0]
        if o3["state"] == "reserved":
            r3 = o3["range"]
            self.assertFalse(
                not (r3["row1"] < r["row0"] or r3["row0"] > r["row1"]
                     or r3["col1"] < r["col0"] or r3["col0"] > r["col1"]))

    def test_rearrange_preserves_occupancies_and_satisfied(self):
        svc = self._world_6x6()
        svc.create_order([
            {"pattern": [["R"]], "margin": 1},   # A
            {"pattern": [["R", "R"], ["R", "R"]], "margin": 0},  # B
        ], order_id="O")
        first = svc.arrange("O")
        occ_a = first["items"][0]["occupancy_id"]
        occ_b = first["items"][1]["occupancy_id"]
        # A 领单并裁完 -> 已满足；B 保持未领单占用
        t, _ = svc.claim(occ_a, ticket_id="CUT-A")
        svc.report("CUT-A", "cut")
        again = svc.arrange("O")
        states = [(it["index"], it["state"]) for it in again["items"]]
        self.assertEqual(states[0][1], "satisfied")
        self.assertEqual(states[1][1], "reserved")
        self.assertEqual(again["items"][1]["occupancy_id"], occ_b)
        # 已满足件不产生新占用
        self.assertEqual(again["arrange"]["new_placed"], 0)

    def test_find_placements_respects_blocked_mask_and_color(self):
        svc = CuttingService()
        roll = svc.register_roll(fake_session("S1", zones=list(range(1, 10))),
                                 rect_grid(3, 3), roll_id="R")
        opts = find_placements(roll, [["R"]], 1, blocked_mask=0)
        self.assertEqual(len(opts), 1)  # 3x3 留边块在 3x3 格上只有 (0,0)
        opts2 = find_placements(roll, [["R"]], 0, blocked_mask=0)
        self.assertEqual(len(opts2), 9)  # 1x1 任意格
        # 封住 (0,0) 位
        blocked = 1 << 0
        opts3 = find_placements(roll, [["R"]], 0, blocked_mask=blocked)
        self.assertEqual(len(opts3), 8)
        self.assertTrue(all(p.key != ("R", 0, 0) for p in opts3))


# ---------------------------------------------------------------- 裁切单

class TestTicketLifecycle(unittest.TestCase):
    def _one_placed(self, data_dir=None):
        svc = CuttingService(data_dir=data_dir)
        svc.register_roll(fake_session("S1", zones=list(range(1, 10))),
                          rect_grid(3, 3), roll_id="R")
        svc.create_order([{"pattern": [["R"]], "margin": 1}], order_id="O")
        item = arrange_first(svc, "O")
        return svc, item["occupancy_id"]

    def test_cut_permanently_consumes_range(self):
        svc, occ_id = self._one_placed()
        ticket, replayed = svc.claim(occ_id, ticket_id="T1")
        self.assertFalse(replayed)
        self.assertEqual(ticket.status, "open")
        receipt = svc.report("T1", "cut")
        self.assertTrue(receipt["consumed_permanently"])
        self.assertFalse(receipt["quarantined"])
        # 同范围不能再排：新订单同款在 3x3 卷上缺份
        svc.create_order([{"pattern": [["R"]], "margin": 1}], order_id="O2")
        item = arrange_first(svc, "O2")
        self.assertEqual(item["state"], "missing")
        self.assertEqual(svc.tickets["T1"].status, "cut")
        self.assertEqual(len(svc.cuts), 1)

    def test_uncut_releases_and_sample_can_rearrange(self):
        svc, occ_id = self._one_placed()
        svc.claim(occ_id, ticket_id="T1")
        receipt = svc.report("T1", "uncut")
        self.assertTrue(receipt["occupancy_released"])
        self.assertEqual(svc.occupancies[occ_id].status, "released")
        order = svc.order_detail("O")
        self.assertEqual(order["items"][0]["state"], "missing")
        # 再次补排可拿回同一落点
        item = arrange_first(svc, "O")
        self.assertEqual(item["state"], "reserved")
        self.assertEqual((item["range"]["row0"], item["range"]["col0"]),
                         (0, 0))
        # 旧单不能再报告（已结案）——同结果重送返回原受理结果
        dup = svc.report("T1", "uncut")
        self.assertTrue(dup["duplicate"])

    def test_report_idempotent_same_result_and_contradiction_rejected(self):
        svc, occ_id = self._one_placed()
        svc.claim(occ_id, ticket_id="T1")
        first = svc.report("T1", "cut")
        second = svc.report("T1", "cut")
        self.assertEqual(second["cut_id"], first["cut_id"])
        self.assertTrue(second["duplicate"])
        with self.assertRaises(CutError) as cm:
            svc.report("T1", "uncut")
        self.assertEqual(cm.exception.status, 409)
        # 矛盾后状态不变
        self.assertEqual(svc.tickets["T1"].result, "cut")

    def test_claim_idempotent_with_same_ticket_number(self):
        svc = CuttingService()
        svc.register_roll(fake_session("S1", zones=list(range(1, 37))),
                          rect_grid(6, 6), roll_id="R")
        svc.create_order([{"pattern": [["R"]], "margin": 0}], order_id="O1")
        occ1 = arrange_first(svc, "O1")["occupancy_id"]  # 落点 (0,0)
        t1, replay1 = svc.claim(occ1, ticket_id="T-SAME")
        self.assertFalse(replay1)
        t2, replay2 = svc.claim(occ1, ticket_id="T-SAME")
        self.assertTrue(replay2)
        self.assertIs(t1, t2)

        # 第二件 1x1 样片避开已领单占用，落到 (0,1)
        svc.create_order([{"pattern": [["R"]], "margin": 0}], order_id="O2")
        occ2 = arrange_first(svc, "O2")["occupancy_id"]
        self.assertIsNotNone(occ2)
        self.assertNotEqual(occ2, occ1)
        # 同一编号用于别的占用 -> 矛盾拒绝
        with self.assertRaises(CutError) as cm:
            svc.claim(occ2, ticket_id="T-SAME")
        self.assertEqual(cm.exception.status, 409)
        # 已被领取的占用换编号再领 -> 409，绝不发两张单
        with self.assertRaises(CutError) as cm:
            svc.claim(occ1, ticket_id="T-OTHER")
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(len([t for t in svc.tickets.values()
                             if t.occupancy_id == occ1]), 1)
        # 无编号重复领同一占用同样拒绝（避免隐式重复发单）
        with self.assertRaises(CutError):
            svc.claim(occ1)

    def test_order_query_finds_open_tickets(self):
        svc, occ_id = self._one_placed()
        svc.claim(occ_id, ticket_id="T-OPEN")
        view = svc.order_detail("O")
        self.assertEqual(view["open_tickets"], ["T-OPEN"])
        self.assertEqual(view["tickets"][0]["status"], "open")
        svc.report("T-OPEN", "uncut")
        view2 = svc.order_detail("O")
        self.assertEqual(view2["open_tickets"], [])
        self.assertEqual(view2["tickets"][0]["status"], "uncut")

    def test_bad_report_result_and_missing_ticket(self):
        svc, _ = self._one_placed()
        with self.assertRaises(CutError):
            svc.report("NOPE", "cut")
        with self.assertRaises(CutError):
            svc.report("T", "maybe")


# ---------------------------------------------------------------- 报疵

class TestDefects(unittest.TestCase):
    def _world(self):
        svc = CuttingService()
        svc.register_roll(fake_session("S6"), rect_grid(6, 6), roll_id="R")
        svc.create_order([
            {"pattern": [["R"]], "margin": 1},          # A -> (0,0)-(2,2)
            {"pattern": [["R", "R"], ["R", "R"]],
             "margin": 0},                             # B -> (0,3)-(1,4)
        ], order_id="O")
        res = svc.arrange("O")
        return svc, res

    def test_defect_revokes_unclaimed_occupancy_and_recut_uses_good_cells(self):
        svc, res = self._world()
        occ_a = res["items"][0]["occupancy_id"]
        # 疵区盖住 A 范围的一角且 A 尚未领单
        out = svc.add_defect("R", {"row0": 2, "col0": 2, "row1": 2,
                                   "col1": 2, "reason": "油污"})
        self.assertEqual(len(out["revoked_occupancies"]), 1)
        self.assertEqual(out["revoked_occupancies"][0]["occupancy_id"], occ_a)
        self.assertEqual(svc.occupancies[occ_a].status, "revoked")
        self.assertEqual(svc.order_detail("O")["items"][0]["state"], "missing")
        # 旧占用领单必须失败（报疵先受理）
        with self.assertRaises(CutError) as cm:
            svc.claim(occ_a, ticket_id="OLD")
        self.assertEqual(cm.exception.status, 409)
        # 补排：A 绕开疵点与 B 的有效占用，落到 (2,3)-(4,5)
        again = svc.arrange("O")
        a = again["items"][0]
        self.assertEqual(a["state"], "reserved")
        self.assertEqual((a["range"]["row0"], a["range"]["col0"],
                          a["range"]["row1"], a["range"]["col1"]),
                         (2, 3, 4, 5))
        # 新占用可正常领单、裁完且不隔离
        t, _ = svc.claim(a["occupancy_id"], ticket_id="CUT-NEW")
        rep = svc.report("CUT-NEW", "cut")
        self.assertFalse(rep["quarantined"])
        self.assertEqual(svc.order_detail("O")["items"][0]["state"],
                         "satisfied")

    def test_defect_on_claimed_ticket_quarantines_cut_and_allows_recut(self):
        svc, res = self._world()
        occ_a = res["items"][0]["occupancy_id"]
        svc.claim(occ_a, ticket_id="CUT-A")
        # 报疵触及已领单范围：原单保留、继续独占
        out = svc.add_defect("R", {"row0": 2, "col0": 2, "row1": 2,
                                   "col1": 2})
        self.assertEqual([t["ticket_id"] for t in out["flagged_tickets"]],
                         ["CUT-A"])
        self.assertEqual(out["revoked_occupancies"], [])
        self.assertEqual(svc.tickets["CUT-A"].status, "open")
        # 裁床结案 -> 实际裁出的样片隔离，订单恢复缺份
        rep = svc.report("CUT-A", "cut")
        self.assertTrue(rep["quarantined"])
        q = svc.quarantined()
        self.assertEqual(len(q), 1)
        self.assertEqual(q[0]["cut_id"], rep["cut_id"])
        self.assertEqual(svc.order_detail("O")["items"][0]["state"], "missing")
        # 补裁 -> 新落点 -> 领单 -> 已裁合格
        again = svc.arrange("O")
        a = again["items"][0]
        self.assertEqual((a["range"]["row0"], a["range"]["col0"]), (2, 3))
        svc.claim(a["occupancy_id"], ticket_id="CUT-A2")
        rep2 = svc.report("CUT-A2", "cut")
        self.assertFalse(rep2["quarantined"])
        view = svc.order_detail("O")
        self.assertEqual(view["items"][0]["state"], "satisfied")
        # 隔离记录仍可查询，且只有第一次那条
        self.assertEqual(len(svc.quarantined()), 1)

    def test_defect_on_already_cut_range_quarantines_immediately(self):
        svc, res = self._world()
        occ_a = res["items"][0]["occupancy_id"]
        svc.claim(occ_a, ticket_id="CUT-A")
        first = svc.report("CUT-A", "cut")
        self.assertFalse(first["quarantined"])
        self.assertEqual(svc.order_detail("O")["items"][0]["state"],
                         "satisfied")
        # 事后报疵触及已裁范围 -> 立即隔离，订单恢复缺份，范围仍耗用
        out = svc.add_defect("R", {"row0": 0, "col0": 0, "row1": 1,
                                   "col1": 1})
        self.assertEqual(len(out["quarantined_cuts"]), 1)
        self.assertTrue(out["quarantined_cuts"][0]["quarantined"])
        view = svc.order_detail("O")
        self.assertEqual(view["items"][0]["state"], "missing")
        self.assertEqual(view["quarantined_cuts"][0]["cut_id"],
                         first["cut_id"])
        # 原范围永久耗用：补排的 A 不能回到 (0,0)
        again = svc.arrange("O")
        a = again["items"][0]
        self.assertNotEqual((a["range"]["row0"], a["range"]["col0"]),
                            (0, 0))

    def test_defect_rect_out_of_bounds_rejected(self):
        svc, _ = self._world()
        with self.assertRaises(CutError) as cm:
            svc.add_defect("R", {"row0": 0, "col0": 0, "row1": 9,
                                 "col1": 9})
        self.assertEqual(cm.exception.status, 400)
        with self.assertRaises(CutError):
            svc.add_defect("NO-ROLL", {"row0": 0, "col0": 0,
                                       "row1": 0, "col1": 0})

    def test_claim_defect_race_has_defined_order_and_never_double_ticket(self):
        rng = random.Random(20261202)
        svc = CuttingService()
        claim_wins = 0
        defect_wins = 0
        rounds = 120
        for rnd in range(rounds):
            svc.register_roll(fake_session(f"S{rnd}", zones=list(range(1, 10))),
                               rect_grid(3, 3), roll_id=f"R{rnd}")
            svc.create_order([{"pattern": [["R"]], "margin": 1}],
                            order_id=f"O{rnd}")
            item = arrange_first(svc, f"O{rnd}")
            occ_id = item["occupancy_id"]
            occ = svc.occupancies[occ_id]
            barrier = threading.Barrier(2)
            outcome = {}
            # 屏障放行后加独立随机微扰，避免“后到屏障者先拿锁”的系统性偏向，
            # 使两种受理先后在真并发下都被锻炼到。
            jitter_c = rng.uniform(0, 0.003)
            jitter_d = rng.uniform(0, 0.003)

            def do_claim():
                barrier.wait()
                if jitter_c > 0:
                    time.sleep(jitter_c)
                try:
                    t, _ = svc.claim(occ_id, ticket_id=f"T{rnd}")
                    outcome["claim"] = ("ok", t.ticket_id)
                except CutError as exc:
                    outcome["claim"] = ("err", exc.status)

            def do_defect():
                barrier.wait()
                if jitter_d > 0:
                    time.sleep(jitter_d)
                try:
                    out = svc.add_defect(
                        f"R{rnd}",
                        {"row0": occ.r0, "col0": occ.c0,
                         "row1": occ.r1, "col1": occ.c1})
                    outcome["defect"] = ("ok", out)
                except CutError as exc:
                    outcome["defect"] = ("err", exc.status)

            threads = [threading.Thread(target=do_claim),
                       threading.Thread(target=do_defect)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=10)
            self.assertFalse(any(th.is_alive() for th in threads))

            final_occ = svc.occupancies[occ_id]
            if outcome["claim"][0] == "ok":
                claim_wins += 1
                tid = outcome["claim"][1]
                self.assertEqual(final_occ.status, "claimed")
                self.assertIn(tid, svc.tickets)
                self.assertEqual(svc.tickets[tid].status, "open")
                # 领单先受理：报疵必须把原单标记为待隔离而非撤销
                self.assertEqual(outcome["defect"][0], "ok")
                self.assertTrue(
                    any(t["ticket_id"] == tid
                        for t in outcome["defect"][1]["flagged_tickets"]))
                self.assertEqual(
                    outcome["defect"][1]["revoked_occupancies"], [])
            else:
                defect_wins += 1
                self.assertEqual(outcome["claim"], ("err", 409))
                self.assertEqual(final_occ.status, "revoked")
                self.assertNotIn(f"T{rnd}", svc.tickets)
                self.assertEqual(outcome["defect"][0], "ok")
                self.assertTrue(
                    any(o["occupancy_id"] == occ_id
                        for o in outcome["defect"][1]["revoked_occupancies"]))
        # 真并发下两种先后都应出现（确定性分支另由上面的顺序用例保证）
        self.assertGreater(claim_wins, 0, "领单先受理的竞态未出现")
        self.assertGreater(defect_wins, 0, "报疵先受理的竞态未出现")


# ---------------------------------------------------------------- 持久化

class TestPersistence(unittest.TestCase):
    def test_state_survives_service_reload(self):
        data_dir = tempfile.mkdtemp(prefix="cut-test-")
        svc = CuttingService(data_dir=data_dir)
        svc.register_roll(fake_session("S1", zones=list(range(1, 37))),
                          rect_grid(6, 6), roll_id="R1")
        svc.create_order([
            {"pattern": [["R"]], "margin": 1},
            {"pattern": [["R", "R"], ["R", "R"]], "margin": 0},
        ], order_id="O1")
        svc.arrange("O1")
        occ = svc.orders["O1"].items[0].occupancy_id
        svc.claim(occ, ticket_id="T1")
        svc.add_defect("R1", {"row0": 2, "col0": 2, "row1": 2, "col1": 2})
        svc.report("T1", "cut")

        svc2 = CuttingService(data_dir=data_dir)
        self.assertEqual(set(svc2.rolls), {"R1"})
        self.assertEqual(set(svc2.orders), {"O1"})
        self.assertEqual(set(svc2.tickets), {"T1"})
        self.assertEqual(len(svc2.cuts), 1)
        self.assertEqual(len(svc2.defects), 1)
        self.assertEqual(svc2.tickets["T1"].quarantined, True)
        view = svc2.order_detail("O1")
        self.assertEqual(view["items"][0]["state"], "missing")
        self.assertEqual(len(view["quarantined_cuts"]), 1)
        # 重载后仍可继续办理：补排 -> 领单 -> 报告
        again = svc2.arrange("O1")
        a = again["items"][0]
        self.assertEqual(a["state"], "reserved")
        svc2.claim(a["occupancy_id"], ticket_id="T2")
        rep = svc2.report("T2", "cut")
        self.assertFalse(rep["quarantined"])
        # 再次落盘并第三次加载，新业务也在
        svc3 = CuttingService(data_dir=data_dir)
        self.assertEqual(set(svc3.tickets), {"T1", "T2"})
        self.assertEqual(svc3.order_detail("O1")["items"][0]["state"],
                         "satisfied")


# ---------------------------------------------------------------- HTTP 端到端

class TestHTTPCuttingFlow(unittest.TestCase):
    def test_full_http_flow_registration_arrange_claim_report_defect(self):
        with ServerCtx() as srv:
            cli = Client(srv.port)
            complete_chain_session(cli, "loom-1", n=12)
            st, body = cli.req("POST", "/rolls", {
                "id": "ROLL-HTTP", "session_id": "loom-1",
                "grid": rect_grid(3, 4, start=1)})
            self.assertEqual(st, 201, body)
            self.assertEqual(body["rows"], 3)
            self.assertEqual(body["colors"]["1"], "R")

            # 同会话重复登记 -> 409
            st, body = cli.req("POST", "/rolls", {
                "session_id": "loom-1", "grid": rect_grid(3, 4)})
            self.assertEqual(st, 409)

            st, body = cli.req("POST", "/orders", {
                "id": "ORD-HTTP",
                "items": [{"pattern": [["R"]], "margin": 1}]})
            self.assertEqual(st, 201, body)

            st, body = cli.req("POST", "/orders/ORD-HTTP/arrange", {})
            self.assertEqual(st, 200, body)
            rng = body["items"][0]["range"]
            self.assertEqual((rng["row0"], rng["col0"], rng["row1"],
                              rng["col1"]), (0, 0, 2, 2))
            occ_id = body["items"][0]["occupancy_id"]

            st, body = cli.req("POST", "/tickets",
                               {"occupancy_id": occ_id,
                                "ticket_id": "CUT-HTTP-1"})
            self.assertEqual(st, 201, body)
            self.assertEqual(body["status"], "open")

            st, body = cli.req("GET", "/orders/ORD-HTTP")
            self.assertEqual(st, 200)
            self.assertEqual(body["open_tickets"], ["CUT-HTTP-1"])

            st, body = cli.req("POST", "/tickets/CUT-HTTP-1/report",
                              {"result": "cut"})
            self.assertEqual(st, 200, body)
            self.assertTrue(body["consumed_permanently"])

            # 重复报告同结果 -> 原受理结果
            st, dup = cli.req("POST", "/tickets/CUT-HTTP-1/report",
                              {"result": "cut"})
            self.assertEqual(st, 200)
            self.assertTrue(dup["duplicate"])
            self.assertEqual(dup["cut_id"], body["cut_id"])
            # 矛盾结果 -> 409
            st, bad = cli.req("POST", "/tickets/CUT-HTTP-1/report",
                               {"result": "uncut"})
            self.assertEqual(st, 409)

            st, body = cli.req("GET", "/quarantine")
            self.assertEqual(st, 200)
            self.assertEqual(body["quarantined_cuts"], [])

            # 路由不存在/方法错误
            st, _ = cli.req("GET", "/nope")
            self.assertEqual(st, 404)

    def test_concurrent_claims_same_occupancy_issues_one_ticket(self):
        with ServerCtx() as srv:
            svc = srv.httpd.state.cutting
            svc.register_roll(fake_session("S-CONT", zones=list(range(1, 10))),
                             rect_grid(3, 3), roll_id="ROLL-C")
            svc.create_order([{"pattern": [["R"]], "margin": 1}],
                             order_id="ORD-C")
            occ_id = arrange_first(svc, "ORD-C")["occupancy_id"]
            cli = Client(srv.port)

            def claim(i):
                return cli.req("POST", "/tickets", {
                    "occupancy_id": occ_id, "ticket_id": f"T-CONT-{i}"})

            with ThreadPoolExecutor(max_workers=16) as pool:
                results = list(pool.map(claim, range(24)))
            created = [r for st, r in results if st == 201]
            conflict = [r for st, r in results if st == 409]
            self.assertEqual(len(created), 1, results)
            self.assertEqual(len(conflict), 23)
            tickets = [t for t in svc.tickets.values()
                       if t.occupancy_id == occ_id]
            self.assertEqual(len(tickets), 1)
            self.assertEqual(tickets[0].ticket_id, created[0]["ticket_id"])

    def test_concurrent_arrange_two_orders_contend_same_material(self):
        with ServerCtx() as srv:
            svc = srv.httpd.state.cutting
            svc.register_roll(fake_session("S-C2", zones=list(range(1, 10))),
                             rect_grid(3, 3), roll_id="ROLL-C2")
            svc.create_order([{"pattern": [["R"]], "margin": 1}],
                             order_id="ORD-A")
            svc.create_order([{"pattern": [["R"]], "margin": 1}],
                             order_id="ORD-B")
            cli = Client(srv.port)
            with ThreadPoolExecutor(max_workers=2) as pool:
                ra, rb = pool.map(
                    lambda oid: cli.req("POST", f"/orders/{oid}/arrange", {}),
                    ["ORD-A", "ORD-B"])
            states = sorted([ra[1]["items"][0]["state"],
                             rb[1]["items"][0]["state"]])
            self.assertEqual(states, ["missing", "reserved"])
            active = [o for o in svc.occupancies.values()
                      if o.status == "reserved"]
            self.assertEqual(len(active), 1)


class TestRestartOverHTTP(unittest.TestCase):
    """重启（新服务实例 + 同一落盘目录）前后办理同一张裁切单。"""

    def test_report_same_ticket_before_and_after_restart(self):
        data_dir = tempfile.mkdtemp(prefix="cut-restart-")
        with ServerCtx(data_dir=data_dir) as srv1:
            cli = Client(srv1.port)
            complete_chain_session(cli, "loom-restart", n=CHAIN_N)
            st, body = cli.req("POST", "/rolls", {
                "id": "ROLL-R", "session_id": "loom-restart",
                "grid": rect_grid(3, 4)})  # 12 格 R
            self.assertEqual(st, 201, body)

            # O1：3x3 留边块 -> (0,0)-(2,2)，领 T1 并在重启前裁完
            cli.req("POST", "/orders", {"id": "ORD-R1", "items": [
                {"pattern": [["R"]], "margin": 1}]})
            a1 = cli.req("POST", "/orders/ORD-R1/arrange", {})[1]["items"][0]
            self.assertEqual((a1["range"]["row0"], a1["range"]["col0"]),
                             (0, 0))
            st, t1 = cli.req("POST", "/tickets",
                             {"occupancy_id": a1["occupancy_id"],
                              "ticket_id": "CUT-R1"})
            self.assertEqual(st, 201, t1)
            st, rep1 = cli.req("POST", "/tickets/CUT-R1/report",
                               {"result": "cut"})
            self.assertEqual(st, 200, rep1)
            cut_id_1 = rep1["cut_id"]

            # O2：1x1 无边 -> 只剩第 3 列三个格，字典序落点 (0,3)；
            # 领 T2 但不报告，跨重启保持未结案
            cli.req("POST", "/orders", {"id": "ORD-R2", "items": [
                {"pattern": [["R"]], "margin": 0}]})
            a2 = cli.req("POST", "/orders/ORD-R2/arrange", {})[1]["items"][0]
            self.assertEqual((a2["range"]["row0"], a2["range"]["col0"]),
                             (0, 3), a2)
            st, t2 = cli.req("POST", "/tickets",
                             {"occupancy_id": a2["occupancy_id"],
                              "ticket_id": "CUT-R2"})
            self.assertEqual(st, 201, t2)

        # 重启：新进程语义上的新服务实例，同一数据目录
        with ServerCtx(data_dir=data_dir) as srv2:
            cli = Client(srv2.port)
            st, health = cli.req("GET", "/health")
            self.assertEqual(st, 200)
            self.assertEqual(health["persistence"], data_dir)

            # 订单查询找回未结案裁切单 T2；T1 仍为已裁
            st, o2 = cli.req("GET", "/orders/ORD-R2")
            self.assertEqual(st, 200, o2)
            self.assertEqual(o2["open_tickets"], ["CUT-R2"])
            self.assertEqual(o2["tickets"][0]["status"], "open")
            st, t2q = cli.req("GET", "/tickets/CUT-R2")
            self.assertEqual(st, 200)
            self.assertEqual(t2q["range"]["col0"], 3)

            st, o1 = cli.req("GET", "/orders/ORD-R1")
            self.assertEqual(o1["items"][0]["state"], "satisfied")
            self.assertEqual(o1["tickets"][0]["status"], "cut")

            # 重启后回报同一张 T1（相同结果重送）-> 原受理结果
            st, dup = cli.req("POST", "/tickets/CUT-R1/report",
                              {"result": "cut"})
            self.assertEqual(st, 200, dup)
            self.assertTrue(dup["duplicate"])
            self.assertEqual(dup["cut_id"], cut_id_1)
            # 矛盾结果在重启后仍被拒绝
            st, bad = cli.req("POST", "/tickets/CUT-R1/report",
                              {"result": "uncut"})
            self.assertEqual(st, 409)

            # 重启后继续办理 T2：报疵触及它 -> 结案时隔离 -> 补排链路可用
            st, defect = cli.req("POST", "/rolls/ROLL-R/defects", {
                "row0": 0, "col0": 3, "row1": 0, "col1": 3})
            self.assertEqual(st, 201, defect)
            self.assertEqual([t["ticket_id"]
                              for t in defect["flagged_tickets"]],
                             ["CUT-R2"])
            st, rep2 = cli.req("POST", "/tickets/CUT-R2/report",
                               {"result": "cut"})
            self.assertEqual(st, 200, rep2)
            self.assertTrue(rep2["quarantined"])
            st, q = cli.req("GET", "/quarantine")
            self.assertEqual(st, 200)
            self.assertEqual(len(q["quarantined_cuts"]), 1)
            self.assertEqual(q["quarantined_cuts"][0]["ticket_id"], "CUT-R2")


# ---------------------------------------------------------------- 可复跑示例

class TestDemoScript(unittest.TestCase):
    def test_examples_cutting_demo_runs_over_real_http_with_restart(self):
        script = os.path.join(REPO_ROOT, "examples", "cutting_demo.py")
        proc = subprocess.run(
            [sys.executable, script], cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=240)
        self.assertEqual(proc.returncode, 0,
                         f"demo 失败\nSTDOUT:\n{proc.stdout}\n"
                         f"STDERR:\n{proc.stderr}")
        self.assertIn("DEMO OK", proc.stdout)
        self.assertIn("重启", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
