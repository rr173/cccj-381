"""协作改稿与试织发布测试：

  * 批次操作（改色/删除/插入/移动/末尾追加）与批内顺序、基准坐标不偏移；
  * 稳定行身份合并：改色跟行、定位行跟随、删行后同内容新行不认旧身份；
  * 并发改色合并条件、删除/移动冲突、定位行删除冲突、冲突结构化且整批原子；
  * 试织成功/阻塞留档、发布当前版本成功试织闸门、过期/阻塞/重复发布拒绝、
    发布快照冻结；
  * HTTP 凭 publish_id 开机跑完旧图样，直接提交图样开会话的旧用法保留；
  * 并发交稿按最新草稿判定、并发发布只有一张；
  * 原子落盘 + 重启后查询版本/试织/发布、旧稿交回、旧发布开机；
  * 子进程跑 examples/collab_demo.py 可复跑示例。

运行：
    PYTHONPATH=. python3 -m unittest tests.test_collab -v
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError

from loom.drafts import DraftError, DraftService
from loom.server import make_server

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------- 辅助


def chain_fixture(n=3, color="R", sid="S1", start=0, beats=20):
    return {
        "shuttles": [{"id": sid, "color": color, "position": start,
                      "thread": n + 2, "capacity": n + 2}],
        "gates": [{"id": f"G-{sid}-{i}", "shuttle": sid,
                   "src": i - 1, "dst": i,
                   "beats": list(range(1, beats + 1))}
                  for i in range(1, n + 1)],
        "conflicts": [],
    }


def chain_pattern(n=3, color="R", start_zone=1):
    return [[[start_zone + i, color]] for i in range(n)]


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


def run_session_to_completion(cli: Client, sid: str, max_beats=32) -> dict:
    for _ in range(max_beats):
        st, prog = cli.req("GET", f"/sessions/{sid}/progress")
        assert st == 200, prog
        if prog["status"] == "completed":
            return prog
        st, dispatch = cli.req("POST", f"/sessions/{sid}/dispatch")
        assert st == 200, dispatch
        st, receipt = cli.req("POST", f"/sessions/{sid}/receipts", {
            "plan_version": dispatch["plan_version"],
            "beat": dispatch["beat"], "actions": dispatch["actions"]})
        assert st == 200, receipt
    raise AssertionError(f"会话 {sid} 未在 {max_beats} 拍内完成")


def publish_ready_draft(cli: Client, draft_id="P1", n=3,
                        pub_id="PUB-1", trial_id="TRIAL-1",
                        horizon=20):
    """HTTP 走通 建稿->试织成功->发布，返回 (pattern, fixture, pub_body)。"""
    pattern = chain_pattern(n)
    fixture = chain_fixture(n)
    st, body = cli.req("POST", "/patterns",
                       {"id": draft_id, "pattern": pattern})
    assert st == 201, body
    st, trial = cli.req("POST", f"/patterns/{draft_id}/trials", {
        "trial_id": trial_id, "fixture": fixture, "horizon": horizon})
    assert st == 201 and trial["status"] == "success", trial
    st, pub = cli.req("POST", f"/patterns/{draft_id}/publications", {
        "trial_id": trial_id, "publish_id": pub_id})
    assert st == 201, pub
    return pattern, fixture, pub


# ---------------------------------------------------------------- 初稿与版本


class TestDraftCreation(unittest.TestCase):
    def test_create_initial_draft_and_query_current_and_version(self):
        svc = DraftService()
        pattern = [[[1, "R"], [2, "R"]], [[3, "B"]]]
        view = svc.create_draft(pattern, draft_id="P")
        self.assertEqual(view["current_version"], 1)
        self.assertEqual(view["version_count"], 1)
        self.assertEqual(view["current"]["pattern"], pattern)
        self.assertEqual(len(view["current"]["row_ids"]), 2)

        cur = svc.draft_detail("P")
        self.assertEqual(cur["current"]["pattern"], pattern)
        v1 = svc.version_detail("P", 1)
        self.assertEqual(v1["kind"], "initial")
        self.assertEqual(v1["operations"], [])
        self.assertEqual(len(v1["row_ids"]), 2)
        self.assertEqual([s["draft_id"] for s in svc.list_drafts()], ["P"])

        with self.assertRaises(DraftError) as cm:
            svc.draft_detail("NOPE")
        self.assertEqual(cm.exception.status, 404)
        with self.assertRaises(DraftError) as cm:
            svc.version_detail("P", 9)
        self.assertEqual(cm.exception.status, 404)

    def test_bad_pattern_and_duplicate_id_rejected(self):
        svc = DraftService()
        with self.assertRaises(DraftError) as cm:
            svc.create_draft([], draft_id="P0")
        self.assertEqual(cm.exception.status, 400)
        with self.assertRaises(DraftError):
            svc.create_draft([[[1, "R"]], "not-a-row"], draft_id="P1")
        with self.assertRaises(DraftError):
            svc.create_draft([[[1, "R"], [1, "B"]]], draft_id="P2")  # 同行重复区域
        svc.create_draft(chain_pattern(2), draft_id="P3")
        with self.assertRaises(DraftError) as cm:
            svc.create_draft(chain_pattern(2), draft_id="P3")
        self.assertEqual(cm.exception.status, 409)

    def test_empty_batch_is_accepted_as_a_revision_version(self):
        svc = DraftService()
        svc.create_draft(chain_pattern(2), draft_id="P")
        out = svc.submit_revision("P", 1, [])
        self.assertEqual(out["version"], 2)
        self.assertEqual(out["applied_operations"], 0)
        self.assertEqual(out["pattern"], chain_pattern(2))
        self.assertEqual(svc.draft_detail("P")["current_version"], 2)

    def test_unknown_base_version_rejected(self):
        svc = DraftService()
        svc.create_draft(chain_pattern(2), draft_id="P")
        with self.assertRaises(DraftError) as cm:
            svc.submit_revision("P", 9, [])
        self.assertEqual(cm.exception.status, 400)


# ---------------------------------------------------------------- 批次操作语义


class TestBatchOperations(unittest.TestCase):
    def setUp(self):
        self.svc = DraftService()
        # 4 行：R0=[1,R] R1=[2,R] R2=[3,R] R3=[4,R]
        self.pattern = chain_pattern(4)
        self.svc.create_draft(self.pattern, draft_id="P")

    def test_all_four_ops_apply_in_batch_order(self):
        out = self.svc.submit_revision("P", 1, [
            {"op": "recolor", "row": 0, "zone": 1, "color": "B"},
            {"op": "insert", "position": 1, "row": [[5, "Y"]]},
            {"op": "move", "row": 3, "before": 2},
            {"op": "delete", "row": 1},
        ])
        # 顺序应用后的身份结构：
        # recolor R0；N1 插到 R1 前；R3 移到 R2 前；删除 R1（N1 保留）
        self.assertEqual(out["pattern"], [
            [[1, "B"]],   # R0 改色
            [[5, "Y"]],   # 新插入行
            [[4, "R"]],   # R3 移到 R2 前
            [[3, "R"]],   # R2
        ])
        kinds = [r["op"] for r in out["resolution"]]
        self.assertEqual(kinds, ["recolor", "insert", "move", "delete"])
        # 落账事件完整记录
        self.assertEqual([c["kind"] for c in out["changes"]],
                         ["recolor", "insert", "move", "delete"])

    def test_positions_resolve_to_base_identity_not_shifted_indices(self):
        # 3 行基准 [R0,R1,R2]；先把 R0 移到 R2 之前 -> 当前 [R1,R0,R2]；
        # 随后 insert position=1 的定位是基准行 1（R1），不是移位后的下标 1（R0）。
        self.svc.create_draft(chain_pattern(3), draft_id="Q")
        out = self.svc.submit_revision("Q", 1, [
            {"op": "move", "row": 0, "before": 2},
            {"op": "insert", "position": 1, "row": [[9, "Z"]]},
        ])
        self.assertEqual(out["pattern"], [
            [[9, "Z"]],   # 新行在 R1 紧前方（基准 position=1 -> R1）
            [[2, "R"]],   # R1
            [[1, "R"]],   # R0（被前一操作移动）
            [[3, "R"]],   # R2
        ])

    def test_consecutive_inserts_at_same_anchor_earlier_first(self):
        out = self.svc.submit_revision("P", 1, [
            {"op": "insert", "position": 1, "row": [[7, "A"]]},
            {"op": "insert", "position": 1, "row": [[8, "B"]]},
        ])
        # 同一定位行 R1 连续插入：先来者 N1 在前，N2 紧贴 R1
        self.assertEqual(out["pattern"], [
            [[1, "R"]],   # R0
            [[7, "A"]],   # N1 先来
            [[8, "B"]],   # N2 后来
            [[2, "R"]],   # 定位行 R1
            [[3, "R"]],
            [[4, "R"]],
        ])

    def test_insert_position_equal_row_count_appends(self):
        out = self.svc.submit_revision("P", 1, [
            {"op": "insert", "position": 4, "row": [[9, "R"]]},
        ])
        self.assertEqual(out["pattern"][-1], [[9, "R"]])
        self.assertEqual(len(out["pattern"]), 5)

    def test_move_before_end_moves_row_to_tail(self):
        out = self.svc.submit_revision("P", 1, [
            {"op": "move", "row": 0, "before": 4},
        ])
        self.assertEqual(out["pattern"], [
            [[2, "R"]], [[3, "R"]], [[4, "R"]], [[1, "R"]]])

    def test_newly_inserted_row_cannot_be_referenced_within_batch(self):
        # 基准只有 4 行（下标 0..3）；批内插入一行后，row=4 仍不是新行身份，
        # 而是超出基准坐标 -> 整批 400，版本不前进。
        with self.assertRaises(DraftError) as cm:
            self.svc.submit_revision("P", 1, [
                {"op": "insert", "position": 0, "row": [[9, "Q"]]},
                {"op": "delete", "row": 4},
            ])
        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(self.svc.draft_detail("P")["current_version"], 1)

    def test_inserted_row_must_match_pattern_format(self):
        with self.assertRaises(DraftError) as cm:
            self.svc.submit_revision("P", 1, [
                {"op": "insert", "position": 0,
                 "row": [[1, "R"], [1, "B"]]},  # 同行区域重复
            ])
        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(self.svc.draft_detail("P")["current_version"], 1)

    def test_malformed_batches_rejected_400(self):
        bad_batches = [
            "not-a-list",
            [{"no_op": True}],
            [{"op": "frobnicate"}],
            [{"op": "recolor"}],
            [{"op": "recolor", "row": 0, "zone": 1}],          # 缺 color
            [{"op": "recolor", "row": "0", "zone": 1, "color": "R"}],
            [{"op": "recolor", "row": 0, "zone": 1, "color": ""}],
            [{"op": "delete", "row": -1}],
            [{"op": "insert", "position": 0}],                    # 缺 row
            [{"op": "move", "row": 0}],                          # 缺 before
        ]
        for ops in bad_batches:
            with self.subTest(ops=ops):
                with self.assertRaises(DraftError) as cm:
                    self.svc.submit_revision("P", 1, ops)
                self.assertEqual(cm.exception.status, 400, ops)

    def test_same_batch_recolor_twice_last_wins(self):
        out = self.svc.submit_revision("P", 1, [
            {"op": "recolor", "row": 0, "zone": 1, "color": "A"},
            {"op": "recolor", "row": 0, "zone": 1, "color": "B"},
        ])
        self.assertEqual(out["pattern"][0], [[1, "B"]])


# ---------------------------------------------------------------- 身份合并与冲突


class TestIdentityMergeAndConflicts(unittest.TestCase):
    def setUp(self):
        self.svc = DraftService()
        # 三行：A=[1,R] B=[2,R] C=[3,R]
        self.svc.create_draft(chain_pattern(3), draft_id="P")

    def codes(self, fn):
        with self.assertRaises(DraftError) as cm:
            fn()
        self.assertEqual(cm.exception.status, 409)
        return cm.exception.conflicts

    def test_recolor_follows_row_even_if_moved_by_other_revision(self):
        self.svc.submit_revision("P", 1, [
            {"op": "move", "row": 0, "before": 2}])   # A 被移到 C 前 -> [B,A,C]
        out = self.svc.submit_revision("P", 1, [
            {"op": "recolor", "row": 0, "zone": 1, "color": "G"}])
        self.assertEqual(out["pattern"], [
            [[2, "R"]], [[1, "G"]], [[3, "R"]]])

    def test_insert_follows_surviving_anchor_at_its_current_position(self):
        self.svc.submit_revision("P", 1, [
            {"op": "insert", "position": 2, "row": [[9, "R"]]}])  # [A,B,N,C]
        out = self.svc.submit_revision("P", 1, [
            {"op": "insert", "position": 2, "row": [[8, "B"]]}])  # 锚=基准 C
        self.assertEqual(out["pattern"], [
            [[1, "R"]], [[2, "R"]], [[9, "R"]], [[8, "B"]], [[3, "R"]]])

    def test_move_follows_surviving_anchor(self):
        self.svc.submit_revision("P", 1, [
            {"op": "insert", "position": 1, "row": [[9, "R"]]}])  # [A,N,B,C]
        out = self.svc.submit_revision("P", 1, [
            {"op": "move", "row": 2, "before": 0}])  # 基准 C 移到基准 A 前
        # 当前身份顺序 [A,N,B,C]；C 移到 A 紧前 -> [C,A,N,B]
        self.assertEqual(out["pattern"], [
            [[3, "R"]], [[1, "R"]], [[9, "R"]], [[2, "R"]]])

    def test_deleted_row_identity_rejected_even_when_identical_row_reinserted(self):
        # 共享基准为三行 A=[1,R] B=[2,R] C=[3,R]。
        # v2：删掉 A（基准 row0，内容 [[1,R]]）-> [B, C]
        self.svc.submit_revision("P", 1, [{"op": "delete", "row": 0}])
        # v3：基于当前 v2，在定位行 C（v2 下标 1）前插回内容完全相同的
        # 一行（新身份 A'）-> [B, A', C]
        self.svc.submit_revision("P", 2, [
            {"op": "insert", "position": 1, "row": [[1, "R"]]}])
        current = self.svc.draft_detail("P")["current"]
        self.assertEqual([r for row in current["pattern"] for r in row],
                         [[2, "R"], [1, "R"], [3, "R"]])
        self.assertEqual(current["pattern"][1], [[1, "R"]])
        # 写给旧身份 A 的改色/删除仍被拒绝
        conflicts = self.codes(lambda: self.svc.submit_revision("P", 1, [
            {"op": "recolor", "row": 0, "zone": 1, "color": "X"}]))
        self.assertEqual(conflicts[0]["code"], "target_row_deleted")
        conflicts = self.codes(lambda: self.svc.submit_revision("P", 1, [
            {"op": "delete", "row": 0}]))
        self.assertEqual(conflicts[0]["code"], "target_row_deleted")
        # 整批未生效：仍为 v3
        self.assertEqual(self.svc.draft_detail("P")["current_version"], 3)

    def test_concurrent_recolor_conflict_then_merge_when_color_matches(self):
        self.svc.submit_revision("P", 1, [
            {"op": "recolor", "row": 0, "zone": 1, "color": "B"}])  # v2: A=B
        conflicts = self.codes(lambda: self.svc.submit_revision("P", 1, [
            {"op": "recolor", "row": 0, "zone": 1, "color": "Y"}]))
        self.assertEqual([c["code"] for c in conflicts],
                         ["concurrent_recolor"])
        self.assertEqual(conflicts[0]["detail"]["current_color"], "B")
        self.assertEqual(conflicts[0]["detail"]["requested_color"], "Y")
        self.assertEqual(self.svc.draft_detail("P")["current_version"], 2)

        # 本次颜色与现色相同 -> 可合并（收敛），产生新版本
        out = self.svc.submit_revision("P", 1, [
            {"op": "recolor", "row": 0, "zone": 1, "color": "B"}])
        self.assertEqual(out["version"], 3)
        self.assertEqual(out["converged_op_indexes"], [0])
        self.assertEqual(out["pattern"][0][0][1], "B")

    def test_delete_conflicts_if_row_recolored_after_base(self):
        self.svc.submit_revision("P", 1, [
            {"op": "recolor", "row": 0, "zone": 1, "color": "G"}])
        conflicts = self.codes(lambda: self.svc.submit_revision("P", 1, [
            {"op": "delete", "row": 0}]))
        self.assertIn("delete_row_recolored",
                       [c["code"] for c in conflicts])

    def test_delete_conflicts_if_row_explicitly_moved_after_base(self):
        self.svc.submit_revision("P", 1, [
            {"op": "move", "row": 0, "before": 2}])  # A 显式移动
        conflicts = self.codes(lambda: self.svc.submit_revision("P", 1, [
            {"op": "delete", "row": 0}]))
        self.assertIn("delete_row_moved",
                       [c["code"] for c in conflicts])

    def test_move_conflicts_if_source_already_explicitly_moved(self):
        self.svc.submit_revision("P", 1, [
            {"op": "move", "row": 0, "before": 2}])
        conflicts = self.codes(lambda: self.svc.submit_revision("P", 1, [
            {"op": "move", "row": 0, "before": 1}]))
        self.assertIn("move_row_already_moved",
                       [c["code"] for c in conflicts])

    def test_insert_and_move_conflict_when_anchor_deleted(self):
        self.svc.submit_revision("P", 1, [
            {"op": "delete", "row": 1}])  # 删掉 B（基准 row1）
        conflicts = self.codes(lambda: self.svc.submit_revision("P", 1, [
            {"op": "insert", "position": 1, "row": [[9, "R"]]}]))
        self.assertEqual(conflicts[0]["code"], "anchor_row_deleted")
        conflicts = self.codes(lambda: self.svc.submit_revision("P", 1, [
            {"op": "move", "row": 0, "before": 1}]))
        codes = [c["code"] for c in conflicts]
        self.assertIn("anchor_row_deleted", codes)

    def test_conflict_report_points_at_op_and_base_position_and_batch_atomic(self):
        # 一次交回形成 v2：A 移到 C 前、A 改色 G、删除 C（批内顺序应用）
        self.svc.submit_revision("P", 1, [
            {"op": "move", "row": 0, "before": 2},
            {"op": "recolor", "row": 0, "zone": 1, "color": "G"},
            {"op": "delete", "row": 2}])
        before = self.svc.draft_detail("P")["current"]["pattern"]
        self.assertEqual(before, [[[2, "R"]], [[1, "G"]]])
        conflicts = self.codes(lambda: self.svc.submit_revision("P", 1, [
            {"op": "recolor", "row": 0, "zone": 1, "color": "Y"},  # 与 v2 的 G 冲突
            {"op": "insert", "position": 0, "row": [[7, "R"]]},      # 本身可行
            {"op": "delete", "row": 2},                            # 旧 C 已删
        ]))
        self.assertGreaterEqual(len(conflicts), 2)
        for c in conflicts:
            self.assertIn("op_index", c)
            self.assertIn("op", c)
            self.assertIn("base_location", c)
            self.assertIn("code", c)
        # 整批不生效：版本与图样都不变（仍为 v2）
        detail = self.svc.draft_detail("P")
        self.assertEqual(detail["current_version"], 2)
        self.assertEqual(detail["current"]["pattern"], before)

    def test_stale_base_batch_merges_directly_when_still_applicable(self):
        # 别人只改了基准 row2 的颜色；持 v1 的旧稿批次做末尾插入 + 移动 +
        # 改 row1 颜色，全部仍可合并（旧稿可以直接交回，无需重新取稿）。
        self.svc.submit_revision("P", 1, [
            {"op": "recolor", "row": 2, "zone": 3, "color": "B"}])
        out = self.svc.submit_revision("P", 1, [
            {"op": "insert", "position": 3, "row": [[9, "R"]]},
            {"op": "move", "row": 0, "before": 1},   # A 到 B 前（原位附近）
            {"op": "recolor", "row": 1, "zone": 2, "color": "G"},
        ])
        self.assertEqual(out["version"], 3)
        # row2 的并发改色保留；本批改动按身份叠加
        flat = {zone: color for row in out["pattern"] for zone, color in row}
        self.assertEqual(flat[3], "B")   # 并发改色
        self.assertEqual(flat[2], "G")   # 本批改色
        self.assertEqual(flat[9], "R")   # 本批插入


# ---------------------------------------------------------------- 试织与发布


class TestTrialsAndPublish(unittest.TestCase):
    def setUp(self):
        self.svc = DraftService()
        self.fx = chain_fixture(3)
        self.pattern = chain_pattern(3)
        self.svc.create_draft(self.pattern, draft_id="P")

    def trial(self, tid="T1", version=None, horizon=10, fixture=None):
        return self.svc.record_trial("P", {
            "trial_id": tid, "version": version,
            "fixture": fixture or self.fx, "horizon": horizon})

    def test_success_and_blocked_trials_are_recorded(self):
        ok = self.trial("T-OK")
        self.assertEqual(ok["status"], "success")
        self.assertTrue(ok["result"]["feasible"])
        self.assertEqual(ok["result"]["end_beat"], 3)
        self.assertEqual(ok["horizon"], 10)

        blocked = self.trial("T-BAD", horizon=1)  # 3 行至少 3 拍
        self.assertEqual(blocked["status"], "blocked")
        self.assertFalse(blocked["result"]["feasible"])
        self.assertIn("blocker", blocked["result"])

        with self.assertRaises(DraftError) as cm:
            self.svc.record_trial("P", {"trial_id": "T-X", "fixture": {"bad": True}})
        self.assertEqual(cm.exception.status, 400)

        with self.assertRaises(DraftError) as cm:
            self.svc.record_trial("P", {"trial_id": "T-H", "fixture": self.fx,
                                        "horizon": 0})
        self.assertEqual(cm.exception.status, 400)

    def test_publish_success_trial_freezes_params(self):
        t = self.trial("T1")
        pub = self.svc.publish("P", {"trial_id": "T1", "publish_id": "PUB1"})
        self.assertEqual(pub["publish_id"], "PUB1")
        self.assertEqual(pub["trial_id"], "T1")
        self.assertEqual(pub["version"], 1)
        self.assertEqual(pub["pattern"], self.pattern)
        self.assertEqual(pub["fixture"], self.fx)
        self.assertEqual(pub["horizon"], 10)
        self.assertEqual(self.svc.get_publication("PUB1").publish_id, "PUB1")
        self.assertEqual(self.svc.trial_detail("T1")["publish_id"], "PUB1")
        self.assertEqual(len(self.svc.list_publications()), 1)

    def test_blocked_trial_cannot_publish(self):
        self.trial("T-BAD", horizon=1)
        with self.assertRaises(DraftError) as cm:
            self.svc.publish("P", {"trial_id": "T-BAD"})
        self.assertEqual(cm.exception.status, 409)
        self.assertIn("blocked", str(cm.exception))

    def test_stale_successful_trial_cannot_publish_after_revision(self):
        self.trial("T1")
        self.svc.publish("P", {"trial_id": "T1", "publish_id": "PUB1"})
        # 稿子改动 -> v2（末尾插入 zone 9 的新行）
        self.svc.submit_revision("P", 1, [
            {"op": "insert", "position": 3, "row": [[9, "R"]]}])
        # 同一试织（v1）再发布：先撞“一条试织只能发布一次”
        with self.assertRaises(DraftError) as cm:
            self.svc.publish("P", {"trial_id": "T1", "publish_id": "PUB2"})
        self.assertEqual(cm.exception.status, 409)
        self.assertIn("已发布为 PUB1", str(cm.exception))
        # 另一条 v1 成功试织（未发布）-> 版本过期
        self.trial("T1-EXTRA", version=1)
        with self.assertRaises(DraftError) as cm:
            self.svc.publish("P", {"trial_id": "T1-EXTRA"})
        self.assertEqual(cm.exception.status, 409)
        self.assertIn("新版本", str(cm.exception))
        # 对当前 v2 用覆盖 zone 9 的夹具重新试织 -> 成功 -> 可发布
        fx_v2 = {
            "shuttles": [{"id": "S1", "color": "R", "position": 0,
                           "thread": 12, "capacity": 12}],
            "gates": [
                {"id": "G1", "shuttle": "S1", "src": 0, "dst": 1,
                 "beats": list(range(1, 20))},
                {"id": "G2", "shuttle": "S1", "src": 1, "dst": 2,
                 "beats": list(range(1, 20))},
                {"id": "G3", "shuttle": "S1", "src": 2, "dst": 3,
                 "beats": list(range(1, 20))},
                {"id": "G9", "shuttle": "S1", "src": 3, "dst": 9,
                 "beats": list(range(1, 20))}],
            "conflicts": []}
        t2 = self.svc.record_trial("P", {"trial_id": "T2", "fixture": fx_v2})
        self.assertEqual(t2["version"], 2)
        self.assertEqual(t2["status"], "success", t2["result"])
        pub2 = self.svc.publish("P", {"trial_id": "T2", "publish_id": "PUB2"})
        self.assertEqual(pub2["version"], 2)
        self.assertEqual(len(pub2["pattern"]), 4)

    def test_identical_content_new_version_requires_new_trial(self):
        # 单行草稿；v2 批次把颜色改成与基准相同 -> 内容一模一样但版本前进
        svc = DraftService()
        fx = chain_fixture(1)
        svc.create_draft([[[1, "R"]]], draft_id="P")
        t1 = svc.record_trial("P", {"trial_id": "T1", "fixture": fx, "horizon": 5})
        self.assertEqual(t1["status"], "success")
        svc.publish("P", {"trial_id": "T1", "publish_id": "PUB-OLD"})

        rev = svc.submit_revision("P", 1, [
            {"op": "recolor", "row": 0, "zone": 1, "color": "R"}])
        self.assertEqual(rev["version"], 2)
        self.assertEqual(rev["pattern"], [[[1, "R"]]])  # 内容完全相同

        # 旧试织即使内容相同也过期
        with self.assertRaises(DraftError) as cm:
            svc.publish("P", {"trial_id": "T1", "publish_id": "PUB-REUSE"})
        self.assertEqual(cm.exception.status, 409)  # 已发布（先于版本检查）
        t2 = svc.record_trial("P", {"trial_id": "T2", "fixture": fx, "horizon": 5})
        self.assertEqual(t2["version"], 2)
        self.assertEqual(t2["status"], "success")
        pub2 = svc.publish("P", {"trial_id": "T2", "publish_id": "PUB-NEW"})
        self.assertEqual(pub2["version"], 2)

        # 旧发布快照仍是 v1 参数（内容虽同，编号互不影响）
        old = svc.get_publication("PUB-OLD")
        self.assertEqual(old.version, 1)
        self.assertEqual(old.publish_id, "PUB-OLD")

    def test_duplicate_publish_id_and_one_trial_one_publication(self):
        self.trial("T1")
        self.svc.publish("P", {"trial_id": "T1", "publish_id": "DUP"})
        with self.assertRaises(DraftError) as cm:
            self.svc.publish("P", {"trial_id": "T1", "publish_id": "DUP"})
        self.assertEqual(cm.exception.status, 409)
        # 新试织 + 已存在发布编号
        self.trial("T2")
        with self.assertRaises(DraftError) as cm:
            self.svc.publish("P", {"trial_id": "T2", "publish_id": "DUP"})
        self.assertEqual(cm.exception.status, 409)

    def test_publication_snapshot_is_deep_frozen(self):
        fx = chain_fixture(2)
        self.svc.create_draft(chain_pattern(2), draft_id="Q")
        t = self.svc.record_trial("Q", {"trial_id": "TQ", "fixture": fx})
        pub = self.svc.publish("Q", {"trial_id": "TQ", "publish_id": "PQ"})
        # 调用方之后篡改自己的夹具对象，不影响试织/发布快照
        fx["shuttles"][0]["color"] = "ZZ"
        fx["gates"][0]["beats"].append(999)
        self.assertEqual(pub["fixture"]["shuttles"][0]["color"], "R")
        self.assertNotIn(999, pub["fixture"]["gates"][0]["beats"])
        # 之后草稿再改，发布快照不变
        self.svc.submit_revision("Q", 1, [
            {"op": "insert", "position": 2, "row": [[9, "R"]]}])
        self.assertEqual(self.svc.get_publication("PQ").pattern, chain_pattern(2))


# ---------------------------------------------------------------- HTTP 端到端


class TestHTTPCollabFlow(unittest.TestCase):
    def test_pattern_routes_and_version_query_over_http(self):
        with ServerCtx() as srv:
            cli = Client(srv.port)
            st, body = cli.req("POST", "/patterns",
                               {"id": "P-H", "pattern": chain_pattern(2)})
            self.assertEqual(st, 201, body)
            self.assertEqual(body["current_version"], 1)

            st, lst = cli.req("GET", "/patterns")
            self.assertEqual(st, 200)
            self.assertEqual([p["draft_id"] for p in lst["patterns"]], ["P-H"])

            st, v = cli.req("GET", "/patterns/P-H/versions/1")
            self.assertEqual(st, 200)
            self.assertEqual(v["pattern"], chain_pattern(2))

            st, missing = cli.req("GET", "/patterns/NOPE")
            self.assertEqual(st, 404)
            st, badv = cli.req("GET", "/patterns/P-H/versions/7")
            self.assertEqual(st, 404)

            # 冲突经 HTTP 返回 409 + conflicts
            cli.req("POST", "/patterns/P-H/revisions", {
                "base_version": 1,
                "operations": [{"op": "recolor", "row": 0, "zone": 1,
                                 "color": "B"}]})
            st, conf = cli.req("POST", "/patterns/P-H/revisions", {
                "base_version": 1,
                "operations": [{"op": "recolor", "row": 0, "zone": 1,
                                 "color": "Y"}]})
            self.assertEqual(st, 409, conf)
            self.assertEqual(conf["conflicts"][0]["code"],
                             "concurrent_recolor")

    def test_session_boot_by_publish_id_runs_frozen_old_pattern(self):
        with ServerCtx() as srv:
            cli = Client(srv.port)
            pattern, fixture, pub = publish_ready_draft(
                cli, draft_id="PUB-FLOW", n=3, pub_id="PUB-FLOW-1",
                trial_id="TR-FLOW-1", horizon=10)
            self.assertEqual(pub["pattern"], pattern)

            st, sess = cli.req("POST", "/sessions", {
                "id": "sess-pub-1", "publish_id": "PUB-FLOW-1"})
            self.assertEqual(st, 201, sess)
            self.assertEqual(sess["publish_id"], "PUB-FLOW-1")
            self.assertEqual(sess["pattern_version"], 1)
            self.assertEqual(len(sess["initial_plan"]["schedule"]), 3)

            prog = run_session_to_completion(cli, "sess-pub-1")
            self.assertEqual(prog["status"], "completed")
            woven = {z["zone"]: z["color"] for z in prog["woven"]}
            self.assertEqual(woven, {1: "R", 2: "R", 3: "R"})

    def test_old_publish_keeps_booting_after_draft_revised_and_new_publish(self):
        with ServerCtx() as srv:
            cli = Client(srv.port)
            publish_ready_draft(cli, draft_id="P-OLD", n=2,
                               pub_id="PUB-OLD", trial_id="T-OLD", horizon=10)
            # 草稿改版（结构变化），并对新版本做一次（可织的）试织发布
            st, rev = cli.req("POST", "/patterns/P-OLD/revisions", {
                "base_version": 1,
                "operations": [
                    {"op": "insert", "position": 2, "row": [[3, "R"]]},
                ]})
            self.assertEqual(st, 201, rev)
            st, t2 = cli.req("POST", "/patterns/P-OLD/trials", {
                "trial_id": "T-NEW",
                "fixture": chain_fixture(3), "horizon": 10})
            self.assertEqual(st, 201, t2)
            self.assertEqual(t2["status"], "success", t2)
            st, p2 = cli.req("POST", "/patterns/P-OLD/publications", {
                "trial_id": "T-NEW", "publish_id": "PUB-NEW"})
            self.assertEqual(st, 201, p2)

            # 旧发布仍按 v1 的 2 行开机并织完
            st, sess = cli.req("POST", "/sessions", {
                "id": "sess-old", "publish_id": "PUB-OLD"})
            self.assertEqual(st, 201, sess)
            prog = run_session_to_completion(cli, "sess-old")
            self.assertEqual(prog["rows_total"], 2)
            self.assertEqual(prog["status"], "completed")
            self.assertEqual({z["zone"] for z in prog["woven"]}, {1, 2})

            # 新发布按 v2 的 3 行开机
            st, sess2 = cli.req("POST", "/sessions", {
                "id": "sess-new", "publish_id": "PUB-NEW"})
            self.assertEqual(st, 201, sess2)
            prog2 = run_session_to_completion(cli, "sess-new")
            self.assertEqual(prog2["rows_total"], 3)
            self.assertEqual({z["zone"] for z in prog2["woven"]}, {1, 2, 3})

            # 原有直接提交图样开会话的用法保留
            st, direct = cli.req("POST", "/sessions", {
                "id": "sess-direct",
                "fixture": chain_fixture(1),
                "pattern": chain_pattern(1)})
            self.assertEqual(st, 201, direct)
            self.assertNotIn("publish_id", direct)

            # 错误用法
            st, e1 = cli.req("POST", "/sessions", {"publish_id": "PUB-MISSING"})
            self.assertEqual(st, 404)
            st, e2 = cli.req("POST", "/sessions", {
                "publish_id": "PUB-OLD",
                "fixture": chain_fixture(1), "pattern": chain_pattern(1)})
            self.assertEqual(st, 400)

    def test_blocked_trial_publish_over_http_409(self):
        with ServerCtx() as srv:
            cli = Client(srv.port)
            cli.req("POST", "/patterns",
                    {"id": "P-BLK", "pattern": chain_pattern(2)})
            st, t = cli.req("POST", "/patterns/P-BLK/trials", {
                "trial_id": "T-BLK", "fixture": chain_fixture(2),
                "horizon": 1})
            self.assertEqual(st, 201)
            self.assertEqual(t["status"], "blocked")
            st, body = cli.req("POST", "/patterns/P-BLK/publications",
                               {"trial_id": "T-BLK"})
            self.assertEqual(st, 409)


# ---------------------------------------------------------------- 并发


class TestConcurrency(unittest.TestCase):
    def test_concurrent_same_base_revisions_one_wins_others_conflict(self):
        with ServerCtx() as srv:
            cli = Client(srv.port)
            st, _ = cli.req("POST", "/patterns",
                            {"id": "P-C", "pattern": [[[1, "R"]]]})
            self.assertEqual(st, 201)

            def submit(i):
                return cli.req("POST", "/patterns/P-C/revisions", {
                    "base_version": 1,
                    "operations": [{"op": "recolor", "row": 0, "zone": 1,
                                    "color": f"C{i}"}]})

            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(submit, range(12)))
            created = [b for st, b in results if st == 201]
            conflicts = [(st, b) for st, b in results if st == 409]
            self.assertEqual(len(created), 1, results)
            self.assertEqual(len(conflicts), 11)
            for _, body in conflicts:
                self.assertEqual(body["conflicts"][0]["code"],
                                 "concurrent_recolor")
            svc = srv.httpd.state.drafts
            self.assertEqual(svc.draft_detail("P-C")["current_version"], 2)
            winner_color = created[0]["pattern"][0][0][1]
            self.assertEqual(svc.drafts["P-C"].versions[-1].pattern[0][0][1],
                             winner_color)

    def test_concurrent_publish_same_trial_issues_one_publication(self):
        with ServerCtx() as srv:
            cli = Client(srv.port)
            publish_ready_draft(cli, draft_id="P-PC", n=1,
                                pub_id="unused", trial_id="T-PC", horizon=5)
            # publish_ready_draft 已用 PUB-1 发布 T-PC；换一条未发布试织做竞争
            st, t = cli.req("POST", "/patterns/P-PC/trials", {
                "trial_id": "T-RACE", "fixture": chain_fixture(1),
                "horizon": 5})
            self.assertEqual(t["status"], "success")

            def publish(i):
                return cli.req("POST", "/patterns/P-PC/publications", {
                    "trial_id": "T-RACE", "publish_id": f"PUB-RACE-{i}"})

            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(publish, range(12)))
            created = [b for st, b in results if st == 201]
            rejected = [r for r in results if r[0] == 409]
            self.assertEqual(len(created), 1, results)
            self.assertEqual(len(rejected), 11)
            svc = srv.httpd.state.drafts
            pubs = [p for p in svc.publications.values()
                    if p.trial_id == "T-RACE"]
            self.assertEqual(len(pubs), 1)


# ---------------------------------------------------------------- 重启持久化


class TestRestartPersistence(unittest.TestCase):
    def test_versions_trials_publications_survive_restart(self):
        data_dir = tempfile.mkdtemp(prefix="collab-restart-")
        with ServerCtx(data_dir=data_dir) as srv1:
            cli = Client(srv1.port)
            pattern, fixture, pub = publish_ready_draft(
                cli, draft_id="P-R", n=3, pub_id="PUB-R",
                trial_id="T-R", horizon=10)
            self.assertEqual(pub["pattern"], pattern)

            # v2：末尾插入新行（基于 v1 的干净合并）
            st, rev2 = cli.req("POST", "/patterns/P-R/revisions", {
                "base_version": 1,
                "operations": [{"op": "insert", "position": 3,
                                "row": [[9, "R"]]}]})
            self.assertEqual(st, 201, rev2)
            self.assertEqual(rev2["version"], 2)

            # v3：基于当前 v2 给 row0 改色 G
            st, rev3 = cli.req("POST", "/patterns/P-R/revisions", {
                "base_version": 2,
                "operations": [{"op": "recolor", "row": 0, "zone": 1,
                                 "color": "G"}]})
            self.assertEqual(st, 201, rev3)
            self.assertEqual(rev3["version"], 3)

            # 持 v1 的旧稿对同一色格写不同颜色 -> 确定冲突，整批拒绝
            st, conflict = cli.req("POST", "/patterns/P-R/revisions", {
                "base_version": 1,
                "operations": [{"op": "recolor", "row": 0, "zone": 1,
                                 "color": "Y"}]})
            self.assertEqual(st, 409, conflict)
            self.assertEqual(conflict["conflicts"][0]["code"],
                             "concurrent_recolor")

            # 一条阻塞试织记录（v1 + 上限 1，3 行织不完）
            st, blocked = cli.req("POST", "/patterns/P-R/trials", {
                "trial_id": "T-R-BAD", "version": 1,
                "fixture": fixture, "horizon": 1})
            self.assertEqual(st, 201)
            self.assertEqual(blocked["status"], "blocked")

        self.assertTrue(os.path.exists(
            os.path.join(data_dir, "draft_state.json")))

        with ServerCtx(data_dir=data_dir) as srv2:
            cli = Client(srv2.port)
            st, detail = cli.req("GET", "/patterns/P-R")
            self.assertEqual(st, 200, detail)
            self.assertEqual(detail["current_version"], 3)
            self.assertEqual(detail["version_count"], 3)
            self.assertEqual(detail["publication_count"], 1)
            trial_ids = {t["trial_id"] for t in detail["trials"]}
            self.assertIn("T-R", trial_ids)
            self.assertIn("T-R-BAD", trial_ids)

            st, v1 = cli.req("GET", "/patterns/P-R/versions/1")
            self.assertEqual(st, 200)
            self.assertEqual(v1["pattern"], chain_pattern(3))
            st, v3 = cli.req("GET", "/patterns/P-R/versions/3")
            self.assertEqual(v3["pattern"][0], [[1, "G"]])

            st, pubq = cli.req("GET", "/publications/PUB-R")
            self.assertEqual(st, 200)
            self.assertEqual(pubq["pattern"], chain_pattern(3))
            self.assertEqual(pubq["horizon"], 10)

            # 重启后继续向已有图样交回基于旧版本的修改：删基准 row2（C），
            # 该行在 v2/v3 中未被改色或移动 -> 干净合并为 v4
            st, rev_after = cli.req("POST", "/patterns/P-R/revisions", {
                "base_version": 1,
                "operations": [{"op": "delete", "row": 2}]})
            self.assertEqual(st, 201, rev_after)
            self.assertEqual(rev_after["version"], 4)

            # 重启后凭旧发布编号仍可开机并跑完（冻结的 v1 三行）
            st, sess = cli.req("POST", "/sessions", {
                "id": "sess-restart-pub", "publish_id": "PUB-R"})
            self.assertEqual(st, 201, sess)
            prog = run_session_to_completion(cli, "sess-restart-pub")
            self.assertEqual(prog["status"], "completed")
            self.assertEqual({z["zone"] for z in prog["woven"]}, {1, 2, 3})

    def test_service_direct_reload_roundtrip(self):
        data_dir = tempfile.mkdtemp(prefix="collab-svc-")
        svc1 = DraftService(data_dir=data_dir)
        svc1.create_draft(chain_pattern(2), draft_id="D")
        # v2：末尾追加 zone 3 的 R 行
        svc1.submit_revision("D", 1, [
            {"op": "insert", "position": 2, "row": [[3, "R"]]}])
        t = svc1.record_trial("D", {"trial_id": "T",
                                    "fixture": chain_fixture(3)})
        self.assertEqual(t["status"], "success", t["result"])
        svc1.publish("D", {"trial_id": "T", "publish_id": "P"})

        svc2 = DraftService(data_dir=data_dir)
        self.assertEqual(svc2.draft_detail("D")["current_version"], 2)
        self.assertEqual(svc2.get_publication("P").pattern, chain_pattern(3))
        self.assertEqual(svc2.trial_detail("T")["status"], "success")


# ---------------------------------------------------------------- 可复跑示例


class TestCollabDemoScript(unittest.TestCase):
    def test_examples_collab_demo_runs_over_real_http_with_restart(self):
        script = os.path.join(REPO_ROOT, "examples", "collab_demo.py")
        proc = subprocess.run(
            [sys.executable, script], cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0,
                         f"collab_demo 失败\nSTDOUT:\n{proc.stdout}\n"
                         f"STDERR:\n{proc.stderr}")
        self.assertIn("COLLAB DEMO OK", proc.stdout)
        self.assertIn("重启", proc.stdout)
        self.assertIn("冲突", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
