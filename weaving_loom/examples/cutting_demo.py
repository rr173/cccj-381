#!/usr/bin/env python3
"""裁样业务可复跑 HTTP 示例（真实子进程服务 + 重启恢复演练）。

本脚本只依赖标准库，直接通过 HTTP 演练完整工坊流程：

  1. 启动 loom.server 子进程（随机端口 + 全新临时数据目录）；
  2. 经既有织机接口建一条单梭链会话并跑到 completed；
  3. 登记布卷：36 个已织区域（全 R）铺成 6x6 裁床格图；
  4. 建订单（A：1x1 内芯 + 四周 1 格留边；B：2x2 内芯 + 0 留边）；
  5. 补排 -> A 落 (0,0)-(2,2)，B 落 (0,3)-(1,4)（字典序最优）；
  6. 凭 A 的占用领裁切单 CUT-DEMO-A，然后**重启服务进程**；
  7. 重启后查订单找回未结案裁切单；报疵 (2,2) 触及 A 的已领范围；
  8. 回报 A 已裁 -> 裁出记录隔离；同结果重送 -> 原受理结果（幂等）；
  9. 再次补排 -> A 绕开疵点与永久耗用区落到 (2,3)-(4,5)；
  10. 领新单 CUT-DEMO-A2 并报已裁（合格满足）；领 B 的单并报已裁；
  11. 查询订单与隔离记录，打印总结，关闭子进程。

重复运行会使用全新临时数据目录与随机端口，因此可任意复跑：

    python3 examples/cutting_demo.py
    # 或隔离模式（脚本会自行把仓库根加入 sys.path；本脚本不导入 loom）
    python3 -I examples/cutting_demo.py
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
    print(f"[demo] {msg}", flush=True)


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


def chain_fixture(n: int):
    return {
        "shuttles": [{"id": "S1", "color": "R", "position": 0,
                      "thread": n + 2, "capacity": n + 2}],
        "gates": [{"id": f"G{i}", "shuttle": "S1", "src": i - 1, "dst": i,
                   "beats": list(range(1, n + 1))}
                  for i in range(1, n + 1)],
        "conflicts": [],
    }


def main() -> int:
    data_dir = tempfile.mkdtemp(prefix="weaving-cut-demo-")
    port = free_port()
    log(f"数据目录（持久化）: {data_dir}")
    log(f"启动服务于 127.0.0.1:{port}")
    proc = start_server(data_dir, port)
    http = Http(port)
    try:
        # ------------------------------------------------ 1) 织出一卷的布
        n_zones = 36
        sid = "demo-loom-session"
        log(f"创建已完成织机会话 {sid}（单梭链，{n_zones} 个 R 区域）")
        st, body = http.call("POST", "/sessions", {
            "id": sid,
            "fixture": chain_fixture(n_zones),
            "pattern": [[[i, "R"]] for i in range(1, n_zones + 1)]},
            expect=201)
        for _ in range(n_zones):
            _, d = http.call("POST", f"/sessions/{sid}/dispatch",
                             expect=200)
            http.call("POST", f"/sessions/{sid}/receipts", {
                "plan_version": d["plan_version"], "beat": d["beat"],
                "actions": d["actions"]}, expect=200)
        _, prog = http.call("GET", f"/sessions/{sid}/progress", expect=200)
        assert prog["status"] == "completed", prog["status"]
        log(f"织机会话完成：rows_done={prog['rows_done']}，"
            f"woven 区域数={len(prog['woven'])}")

        # ---------------------------------------- 2) 登记布卷：6x6 区域格图
        grid = [[r * 6 + c + 1 for c in range(6)] for r in range(6)]
        st, roll = http.call("POST", "/rolls", {
            "id": "ROLL-DEMO", "session_id": sid, "grid": grid}, expect=201)
        log(f"登记布卷 {roll['roll_id']}: {roll['rows']}x{roll['cols']}，"
            f"颜色快照 {len(roll['colors'])} 个区域")

        # 同会话重复登记必须被拒
        st, dup = http.call("POST", "/rolls", {
            "session_id": sid, "grid": grid})
        assert st == 409, (st, dup)
        log("同一会话第二次登记被拒绝（409）：" + dup["error"])

        # ------------------------------------------------ 3) 建订单
        order_id = "ORDER-DEMO"
        http.call("POST", "/orders", {"id": order_id, "items": [
            {"name": "A-芯1x1留边1", "pattern": [["R"]], "margin": 1},
            {"name": "B-芯2x2留边0",
             "pattern": [["R", "R"], ["R", "R"]], "margin": 0},
        ]}, expect=201)
        log(f"创建订单 {order_id}：A 整块 3x3，B 整块 2x2，方向固定")

        # ------------------------------------------------ 4) 首次补排
        _, arranged = http.call("POST", f"/orders/{order_id}/arrange",
                                {}, expect=200)
        for it in arranged["items"]:
            rng = it["range"]
            log(f"  样片#{it['index']} {it['name']}: 状态={it['state']} "
                f"范围={rng['roll_id']} "
                f"[{rng['row0']},{rng['col0']}..{rng['row1']},{rng['col1']}] "
                f"占用={it['occupancy_id']}")
        a_occ = arranged["items"][0]["occupancy_id"]
        b_occ = arranged["items"][1]["occupancy_id"]
        assert arranged["items"][0]["range"]["row0"] == 0
        assert arranged["items"][0]["range"]["col0"] == 0
        assert arranged["items"][1]["range"]["col0"] == 3

        # ------------------------------------------------ 5) 领 A 的单
        st, ticket_a = http.call("POST", "/tickets", {
            "occupancy_id": a_occ, "ticket_id": "CUT-DEMO-A"}, expect=201)
        log(f"领单成功：{ticket_a['ticket_id']}（状态 open，"
            f"范围 {ticket_a['range']}）")
        # 同编号重送领单 -> 原单回放
        st, replay = http.call("POST", "/tickets", {
            "occupancy_id": a_occ, "ticket_id": "CUT-DEMO-A"})
        assert st == 200 and replay["ticket_id"] == "CUT-DEMO-A"
        log("相同编号重复领单返回原裁切单（200 replay）")

        # ------------------------------------------------ 6) 重启服务
        log("=== 重启服务进程（同一数据目录）===")
        stop_server(proc)
        proc = start_server(data_dir, port)
        http = Http(port)
        _, order_view = http.call("GET", f"/orders/{order_id}", expect=200)
        log(f"重启后订单查询：未结案裁切单={order_view['open_tickets']}")
        assert "CUT-DEMO-A" in order_view["open_tickets"]
        _, tq = http.call("GET", "/tickets/CUT-DEMO-A", expect=200)
        assert tq["status"] == "open"
        log("重启后仍可查到未结案裁切单 CUT-DEMO-A 并继续办理")

        # ------------------------------------------------ 7) 报疵
        _, defect = http.call("POST", "/rolls/ROLL-DEMO/defects", {
            "row0": 2, "col0": 2, "row1": 2, "col1": 2,
            "reason": "实训油污疵点"}, expect=201)
        log(f"报疵 {defect['defect']['defect_id']} @ (2,2)；"
            f"标记待隔离工单={[t['ticket_id'] for t in defect['flagged_tickets']]}")
        assert [t["ticket_id"] for t in defect["flagged_tickets"]] == [
            "CUT-DEMO-A"]

        # ------------------------------------------------ 8) A 报已裁 -> 隔离
        _, rep_a = http.call("POST", "/tickets/CUT-DEMO-A/report",
                             {"result": "cut"}, expect=200)
        log(f"回报 CUT-DEMO-A=已裁：cut_id={rep_a['cut_id']}，"
            f"隔离={rep_a['quarantined']}（疵点触及，样片隔离、范围永久耗用）")
        assert rep_a["quarantined"] is True
        _, dup_rep = http.call("POST", "/tickets/CUT-DEMO-A/report",
                               {"result": "cut"}, expect=200)
        assert dup_rep["duplicate"] is True
        assert dup_rep["cut_id"] == rep_a["cut_id"]
        log("相同编号相同结果重送 -> 返回原受理结果（duplicate=true）")
        st, conflict = http.call("POST", "/tickets/CUT-DEMO-A/report",
                                  {"result": "uncut"})
        assert st == 409
        log("矛盾结果（已裁改报未裁）被拒绝（409）：" + conflict["error"])
        _, q = http.call("GET", "/quarantine", expect=200)
        log(f"隔离裁出记录查询：{[c['cut_id'] for c in q['quarantined_cuts']]}")
        assert len(q["quarantined_cuts"]) == 1

        # ------------------------------------------------ 9) 补排 A
        _, rearranged = http.call("POST", f"/orders/{order_id}/arrange",
                                  {}, expect=200)
        for it in rearranged["items"]:
            rng = it["range"]
            log(f"  补排样片#{it['index']}: 状态={it['state']} "
                + (f"范围=[{rng['row0']},{rng['col0']}..{rng['row1']},"
                   f"{rng['col1']}] 占用={it['occupancy_id']}"
                   if rng else f"缺份（{it['reason']}）"))
        a_new = rearranged["items"][0]
        assert a_new["state"] == "reserved"
        assert (a_new["range"]["row0"], a_new["range"]["col0"]) == (2, 3)
        # B 的旧占用在补排中保留
        assert rearranged["items"][1]["occupancy_id"] == b_occ

        # ---------------------------------------- 10) 领新单并结案（A 合格）
        _, t_a2 = http.call("POST", "/tickets", {
            "occupancy_id": a_new["occupancy_id"],
            "ticket_id": "CUT-DEMO-A2"}, expect=201)
        _, rep_a2 = http.call("POST", "/tickets/CUT-DEMO-A2/report",
                              {"result": "cut"}, expect=200)
        assert rep_a2["quarantined"] is False
        log("补裁 A2 已裁且未触及疵点 -> 合格满足")

        # B 领单、报已裁
        _, t_b = http.call("POST", "/tickets", {
            "occupancy_id": b_occ, "ticket_id": "CUT-DEMO-B"}, expect=201)
        _, rep_b = http.call("POST", "/tickets/CUT-DEMO-B/report",
                              {"result": "cut"}, expect=200)
        assert rep_b["quarantined"] is False
        log("B 已裁合格")

        # ------------------------------------------------ 11) 订单总结
        _, final = http.call("GET", f"/orders/{order_id}", expect=200)
        log(f"订单结案情况：satisfied={final['satisfied_count']}/"
            f"{final['total_count']}，未结案工单={final['open_tickets']}，"
            f"隔离记录={len(final['quarantined_cuts'])}")
        assert final["satisfied_count"] == 2
        assert final["open_tickets"] == []
        assert len(final["quarantined_cuts"]) == 1
        log("全部流程通过：登记/补排/领单/报告/报疵/补裁/重启恢复/幂等")
        print("DEMO OK", flush=True)
        return 0
    finally:
        stop_server(proc)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(f"DEMO FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
