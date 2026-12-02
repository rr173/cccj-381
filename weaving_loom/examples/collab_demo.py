#!/usr/bin/env python3
"""协作改稿 + 试织发布可复跑 HTTP 示例（真实子进程服务 + 重启恢复演练）。

本脚本只依赖标准库，通过 HTTP 演练工坊的离线改稿与试织发布完整链路：

  1. 启动 loom.server 子进程（随机端口 + 全新临时数据目录）；
  2. 用既有「行 + [区域, 颜色]」格式创建图样 PAT-COLLAB 初稿 v1（4 行）；
  3. 对 v1 + 双梭链夹具 + 拍数上限 16 模拟试织 -> 成功，发布
     PUB-COLLAB-OLD（冻结 v1 图样/夹具/上限）；
  4. 凭发布编号开一个织机会话并把 4 拍全部回执跑完 -> completed，
     布面正是 v1 的 {1:R,2:R,4:B,5:B}（旧发布不受后续改稿影响）；
  5. 在线编辑乙基于 v1 交回一批（移动/插入/改色/追加）-> v2；
  6. 离线编辑甲仍拿着 v1 交回一批（改色跟随被移动的行、插入跟随定位行、
     移动、删除）-> 身份合并成功 -> v3，逐行断言合并结果；
  7. 离线编辑丙的旧稿批次同时撞上并发改色/删改/重复移动/定位行已删
     -> 409 且 conflicts 逐条指出操作与原稿位置，整批不生效（仍为 v3）；
  8. 对 v3 试织得到阻塞记录，阻塞试织不能发布；
     丙按「本次颜色与现色相同」修正后重交 -> 收敛合并 -> v4；
  9. 用 v1 的另一张成功试织记录发布 -> 409（试织版本已过期，
     即使内容相同也必须对新版本试织）；
 10. 重启服务进程（同一数据目录）：版本/试织/发布记录均可查询；
     重启后仍可向 PAT-COLLAB 交回基于 v1 的旧稿 -> v5；
     凭旧发布 PUB-COLLAB-OLD 重启后仍能开机（4 拍计划）。

重复运行使用全新临时目录与随机端口，可任意复跑：

    python3 examples/collab_demo.py
    python3 -I examples/collab_demo.py   # 脚本不导入 loom，仅起子进程
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)


def log(msg: str) -> None:
    print(f"[collab-demo] {msg}", flush=True)


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class Http:
    def __init__(self, port: int) -> None:
        self.base = f"http://127.0.0.1:{port}"

    def call(self, method: str, path: str, body=None,
             expect: int | None = None):
        data = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                status = resp.status
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            status = exc.code
            payload = json.loads(exc.read().decode("utf-8"))
        if expect is not None and status != expect:
            raise RuntimeError(
                f"{method} {path} 期望 {expect}，实际 {status}: "
                f"{json.dumps(payload, ensure_ascii=False)}")
        return status, payload

    def wait_health(self, timeout: float = 15.0) -> None:
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                st, body = self.call("GET", "/health")
                if st == 200 and body.get("status") == "ok":
                    return
            except (urllib.error.URLError, ConnectionError, OSError) as exc:
                last = exc
            time.sleep(0.2)
        raise RuntimeError(f"服务未在 {timeout}s 内就绪: {last}")


def start_server(data_dir: str, port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = REPO_ROOT + (os.pathsep + env.get("PYTHONPATH", ""))
    proc = subprocess.Popen(
        [sys.executable, "-m", "loom.server",
         "--host", "127.0.0.1", "--port", str(port),
         "--data-dir", data_dir],
        cwd=REPO_ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    Http(port).wait_health()
    return proc


def stop_server(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def demo_fixture() -> dict:
    """双梭异色双链：SR 沿 0->1->2->3 织 R 区，SB 沿 10->4->5->6 织 B 区。"""
    return {
        "shuttles": [
            {"id": "SR", "color": "R", "position": 0,
             "thread": 12, "capacity": 12},
            {"id": "SB", "color": "B", "position": 10,
             "thread": 12, "capacity": 12},
        ],
        "gates": [
            {"id": "GR1", "shuttle": "SR", "src": 0, "dst": 1,
             "beats": list(range(1, 17))},
            {"id": "GR2", "shuttle": "SR", "src": 1, "dst": 2,
             "beats": list(range(1, 17))},
            {"id": "GR3", "shuttle": "SR", "src": 2, "dst": 3,
             "beats": list(range(1, 17))},
            {"id": "GB1", "shuttle": "SB", "src": 10, "dst": 4,
             "beats": list(range(1, 17))},
            {"id": "GB2", "shuttle": "SB", "src": 4, "dst": 5,
             "beats": list(range(1, 17))},
            {"id": "GB3", "shuttle": "SB", "src": 5, "dst": 6,
             "beats": list(range(1, 17))},
        ],
        "conflicts": [],
    }


V1_PATTERN = [
    [[1, "R"]],
    [[2, "R"]],
    [[4, "B"]],
    [[5, "B"]],
]

# 乙（在线）基于 v1 的一批：移动 R0 到 R3 之前；在基准行 2（R2）前插入
# 新行 N_A；按基准末尾（position=4）追加 N_B。
E2_BATCH = [
    {"op": "move", "row": 0, "before": 3},
    {"op": "insert", "position": 2, "row": [[7, "R"]]},
    {"op": "insert", "position": 4, "row": [[9, "B"]]},
]
V2_EXPECTED = [
    [[2, "R"]],     # R1
    [[7, "R"]],     # N_A（插在 R2 紧前方）
    [[4, "B"]],     # R2
    [[1, "R"]],     # R0（被移动到 R2 之后、R3 之前）
    [[5, "B"]],     # R3
    [[9, "B"]],     # N_B（末尾追加）
]

# 甲（离线，仍看着 v1）的一批：给 R0 的区域 1 改色 G（R0 已被乙移动，
# 改色按身份跟随）；在基准行 1（R1）前插入 N_C；把 R3 移到 R1 之前；
# 删除基准行 2（R2，自基准后未被改过色/移动）。
E1_BATCH = [
    {"op": "recolor", "row": 0, "zone": 1, "color": "G"},
    {"op": "insert", "position": 1, "row": [[8, "G"]]},
    {"op": "move", "row": 3, "before": 1},
    {"op": "delete", "row": 2},
]
V3_EXPECTED = [
    [[8, "G"]],     # N_C
    [[5, "B"]],     # R3（被甲移到 R1 紧前方）
    [[2, "R"]],     # R1
    [[7, "R"]],     # N_A
    [[1, "G"]],     # R0（改色跟着被乙移动过的同一行身份）
    [[9, "B"]],     # N_B
]

# 丙（离线，也看着 v1）的冲突批次：同时制造并发改色分歧、删已改/已移行、
# 移动已被显式移动的行、定位行已被删除。
CONFLICT_BATCH = [
    {"op": "recolor", "row": 0, "zone": 1, "color": "Y"},
    {"op": "delete", "row": 0},
    {"op": "move", "row": 0, "before": 1},
    {"op": "insert", "position": 2, "row": [[9, "R"]]},
]
EXPECTED_CONFLICT_CODES = {
    "concurrent_recolor",
    "delete_row_moved",
    "delete_row_recolored",
    "move_row_already_moved",
    "anchor_row_deleted",
}

# 丙修正后：本次颜色与当前色（甲写入的 G）相同 -> 收敛合并。
CONVERGED_BATCH = [
    {"op": "recolor", "row": 0, "zone": 1, "color": "G"},
]


def run_session_to_completion(http: Http, sid: str) -> dict:
    for _ in range(32):
        _, prog = http.call("GET", f"/sessions/{sid}/progress", expect=200)
        if prog["status"] == "completed":
            return prog
        _, dispatch = http.call("POST", f"/sessions/{sid}/dispatch", expect=200)
        http.call("POST", f"/sessions/{sid}/receipts", {
            "plan_version": dispatch["plan_version"],
            "beat": dispatch["beat"],
            "actions": dispatch["actions"]}, expect=200)
    raise RuntimeError(f"会话 {sid} 超过 32 拍仍未完成")


def main() -> int:
    data_dir = tempfile.mkdtemp(prefix="weaving-collab-demo-")
    port = free_port()
    log(f"数据目录（持久化）: {data_dir}")
    log(f"启动服务于 127.0.0.1:{port}")
    proc = start_server(data_dir, port)
    http = Http(port)
    try:
        # ---------------------------------------- 1) 初稿 v1
        draft_id = "PAT-COLLAB"
        st, draft = http.call("POST", "/patterns", {
            "id": draft_id, "pattern": V1_PATTERN}, expect=201)
        assert draft["current_version"] == 1
        log(f"创建图样 {draft_id} 初稿 v1：{len(V1_PATTERN)} 行 "
            f"{V1_PATTERN}")

        # ---------------------------------------- 2) 试织 v1 并发布旧编号
        fx = demo_fixture()
        _, trial_v1 = http.call("POST", f"/patterns/{draft_id}/trials", {
            "trial_id": "TRIAL-DEMO-V1",
            "version": 1, "fixture": fx, "horizon": 16}, expect=201)
        assert trial_v1["status"] == "success", trial_v1
        log(f"试织 v1 成功：end_beat={trial_v1['result']['end_beat']}，"
            f"换线 {trial_v1['result']['replace_count']} 次；记录 {trial_v1['trial_id']}")
        # 另一张 v1 成功试织留作“过期试织不能发布”的演示
        _, trial_v1_extra = http.call("POST", f"/patterns/{draft_id}/trials", {
            "trial_id": "TRIAL-DEMO-V1-EXTRA",
            "version": 1, "fixture": fx, "horizon": 16}, expect=201)
        assert trial_v1_extra["status"] == "success"

        pub_id = "PUB-COLLAB-OLD"
        st, pub_old = http.call(
            "POST", f"/patterns/{draft_id}/publications",
            {"trial_id": "TRIAL-DEMO-V1", "publish_id": pub_id}, expect=201)
        assert pub_old["pattern"] == V1_PATTERN
        assert pub_old["horizon"] == 16
        log(f"发布 {pub_id}：冻结 v{pub_old['version']} 图样/夹具/上限 "
            f"horizon={pub_old['horizon']}")

        # ---------------------------------------- 3) 旧发布开机并织完
        st, sess_old = http.call("POST", "/sessions", {
            "id": "sess-old-demo", "publish_id": pub_id}, expect=201)
        assert sess_old["publish_id"] == pub_id
        assert len(sess_old["initial_plan"]["schedule"]) == 4
        log(f"凭 {pub_id} 开机会话 {sess_old['session_id']}："
            f"初始计划 {len(sess_old['initial_plan']['schedule'])} 拍"
            "（使用试织冻结参数）")
        prog = run_session_to_completion(http, "sess-old-demo")
        woven = {z["zone"]: z["color"] for z in prog["woven"]}
        assert prog["status"] == "completed"
        assert woven == {1: "R", 2: "R", 4: "B", 5: "B"}, woven
        log(f"旧发布会话织完：布面 {woven} —— 仍是 v1 旧图样，"
            "不受后续改稿影响")

        # ---------------------------------------- 4) 乙的在线合并 -> v2
        st, rev2 = http.call("POST", f"/patterns/{draft_id}/revisions", {
            "base_version": 1, "operations": E2_BATCH}, expect=201)
        assert rev2["version"] == 2, rev2
        assert rev2["pattern"] == V2_EXPECTED, rev2["pattern"]
        log(f"乙基于 v1 交回 3 个操作 -> v2，合并结果：")
        for row, rid in zip(rev2["pattern"], rev2["row_ids"]):
            log(f"    {rid}  {row}")

        # ---------------------------------------- 5) 甲的离线旧稿合并 -> v3
        st, rev3 = http.call("POST", f"/patterns/{draft_id}/revisions", {
            "base_version": 1, "operations": E1_BATCH}, expect=201)
        assert rev3["version"] == 3, rev3
        assert rev3["pattern"] == V3_EXPECTED, rev3["pattern"]
        log("甲的离线批次（base=v1）按行身份合并成功 -> v3：")
        for row, rid in zip(rev3["pattern"], rev3["row_ids"]):
            log(f"    {rid}  {row}")
        log("    要点：R0 被乙移过，甲的改色仍落在 R0（区域1=G）；"
            "插入/移动均跟随仍存在的基准定位行")

        # 指定版本查询：v1 原样可取
        _, v1q = http.call("GET", f"/patterns/{draft_id}/versions/1", expect=200)
        assert v1q["pattern"] == V1_PATTERN
        _, v2q = http.call("GET", f"/patterns/{draft_id}/versions/2", expect=200)
        assert v2q["pattern"] == V2_EXPECTED
        log("查询指定版本：v1 仍为初稿原样，v2 为乙的合并结果")

        # ---------------------------------------- 6) 丙的冲突整批拒绝
        st, conflict = http.call("POST", f"/patterns/{draft_id}/revisions", {
            "base_version": 1, "operations": CONFLICT_BATCH})
        assert st == 409, (st, conflict)
        codes = {c["code"] for c in conflict["conflicts"]}
        assert EXPECTED_CONFLICT_CODES <= codes, (codes, conflict["conflicts"])
        # C0 一处；C1 同时触发“已移动+已改色”两处；C2 触发“源行已移动”
        # （其定位行 R1 仍存在）；C3 定位行 R2 已被甲删除 -> 共 5 条。
        assert len(conflict["conflicts"]) == 5, conflict["conflicts"]
        log(f"丙的批次被整批拒绝（409），收集 {len(conflict['conflicts'])} 处冲突：")
        for c in conflict["conflicts"]:
            log(f"    op#{c['op_index']} {c['code']} @ {c['base_location']}")
            log(f"        {c['message']}")
        _, cur = http.call("GET", f"/patterns/{draft_id}", expect=200)
        assert cur["current_version"] == 3
        assert cur["current"]["pattern"] == V3_EXPECTED
        log("冲突批次未生效：当前草稿仍为 v3，图样内容不变")

        # ---------------------------------------- 7) v3 试织阻塞 + 发布闸门
        _, trial_bad = http.call("POST", f"/patterns/{draft_id}/trials", {
            "trial_id": "TRIAL-DEMO-BAD", "version": 3,
            "fixture": fx, "horizon": 16}, expect=201)
        assert trial_bad["status"] == "blocked", trial_bad
        log(f"对 v3 试织记录阻塞结果：{trial_bad['result']['blocker']['reason']}")
        st, pub_bad = http.call("POST", f"/patterns/{draft_id}/publications", {
            "trial_id": "TRIAL-DEMO-BAD", "publish_id": "PUB-BAD"})
        assert st == 409 and "blocked" in pub_bad["error"]
        log("阻塞试织不能发布（409）：" + pub_bad["error"])

        # ---------------------------------------- 8) 丙修正后收敛 -> v4
        st, rev4 = http.call("POST", f"/patterns/{draft_id}/revisions", {
            "base_version": 1, "operations": CONVERGED_BATCH}, expect=201)
        assert rev4["version"] == 4
        assert rev4["converged_op_indexes"] == [0], rev4.get("converged_op_indexes")
        assert rev4["pattern"] == V3_EXPECTED  # 内容与 v3 一模一样，但新版本号
        log("丙把颜色改成与现色 G 相同后合并成功 -> v4（收敛）；"
            "内容虽与 v3 相同，版本号已前进")

        # ---------------------------------------- 9) 过期试织不能发布
        st, stale_pub = http.call(
            "POST", f"/patterns/{draft_id}/publications",
            {"trial_id": "TRIAL-DEMO-V1-EXTRA", "publish_id": "PUB-STALE"})
        assert st == 409 and "新版本" in stale_pub["error"], stale_pub
        log("用 v1 的成功试织发布被拒（409）：" + stale_pub["error"])
        st, replay_old = http.call(
            "POST", f"/patterns/{draft_id}/publications",
            {"trial_id": "TRIAL-DEMO-V1", "publish_id": "PUB-DUP"})
        assert st == 409 and "已发布为 PUB-COLLAB-OLD" in replay_old["error"], replay_old
        log("同一张已发布试织再次发布被拒（409）：" + replay_old["error"])

        # 发布记录查询
        _, pubs = http.call("GET", f"/patterns/{draft_id}/publications",
                            expect=200)
        assert [p["publish_id"] for p in pubs["publications"]] == ["PUB-COLLAB-OLD"]
        _, pub_detail = http.call("GET", "/publications/PUB-COLLAB-OLD",
                                  expect=200)
        assert pub_detail["pattern"] == V1_PATTERN
        log(f"发布记录查询：{[p['publish_id'] for p in pubs['publications']]}；"
            "PUB-COLLAB-OLD 快照仍为 v1")

        # ---------------------------------------- 10) 重启进程
        log("=== 重启服务进程（同一数据目录）===")
        stop_server(proc)
        proc = start_server(data_dir, port)
        http = Http(port)

        _, after = http.call("GET", f"/patterns/{draft_id}", expect=200)
        assert after["current_version"] == 4, after["current_version"]
        assert after["version_count"] == 4
        assert len(after["trials"]) == 3
        assert after["publication_count"] == 1
        log(f"重启后图样 {draft_id}：当前 v{after['current_version']}，"
            f"版本 {after['version_count']} 个，试织 {len(after['trials'])} 条，"
            f"发布 {after['publication_count']} 条")
        _, v1_after = http.call("GET", f"/patterns/{draft_id}/versions/1",
                                expect=200)
        assert v1_after["pattern"] == V1_PATTERN
        _, pub_after = http.call("GET", "/publications/PUB-COLLAB-OLD",
                                 expect=200)
        assert pub_after["pattern"] == V1_PATTERN
        assert pub_after["fixture"]["shuttles"][0]["id"] == "SR"
        log("重启后 v1 版本、试织记录与 PUB-COLLAB-OLD 冻结快照均可查询")

        # 重启后继续向已有图样交回旧稿（base=1）-> v5
        st, rev5 = http.call("POST", f"/patterns/{draft_id}/revisions", {
            "base_version": 1,
            "operations": [{"op": "insert", "position": 0,
                             "row": [[10, "R"]]}]}, expect=201)
        assert rev5["version"] == 5
        # 新行插在基准行 0（R0）当前位置的紧前方；R0 在 v4 顺序中位于第 5 行
        assert rev5["pattern"][4] == [[10, "R"]], rev5["pattern"]
        assert rev5["pattern"][5] == [[1, "G"]]
        log("重启后基于 v1 的旧稿交回成功 -> v5：新行落在仍存在的 R0 紧前方")

        # 重启后旧发布仍可开机
        st, sess_restart = http.call("POST", "/sessions", {
            "id": "sess-old-after-restart", "publish_id": pub_id}, expect=201)
        assert len(sess_restart["initial_plan"]["schedule"]) == 4
        log(f"重启后凭 {pub_id} 再次开机 {sess_restart['session_id']}："
            "4 拍初始计划，参数仍为试织时冻结的 v1 夹具/图样/上限")

        _, health = http.call("GET", "/health", expect=200)
        log(f"健康检查：patterns={health['patterns']} "
            f"trials={health['trials']} publications={health['publications']} "
            f"persistence={health['persistence']}")
        log("全部流程通过：离线改稿成功合并（身份跟随）、冲突整批拒绝并指明"
            "操作/原稿位置、收敛合并、试织闸门、发布冻结、重启恢复、"
            "旧发布前后均可正常开会话")
        print("COLLAB DEMO OK", flush=True)
        return 0
    finally:
        stop_server(proc)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(f"COLLAB DEMO FAILED: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        raise
