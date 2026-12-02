"""本地 HTTP 适配器（不接硬件）。

织机路由：
  POST /sessions                       创建会话并下达初始计划
  GET  /sessions/{id}/progress         实作进度
  GET  /sessions/{id}/recovery         恢复方案查询
  POST /sessions/{id}/dispatch        计划下一拍下达（计划下达不算已织）
  POST /sessions/{id}/receipts         逐拍实际回执
  POST /sessions/{id}/pause            暂停（带至末拍的完整累计实况）
  POST /sessions/{id}/swap             暂停态换梭
  POST /sessions/{id}/replan           恢复规划（可重用未发出动作）
  POST /sessions/{id}/resume           恢复运行
  POST /sessions/{id}/cancel           取消当前计划
  POST /crosscheck                     小织机穷举对照
  POST /solve                          只做一次性排梭求解
  GET  /health                         健康检查

裁样路由（loom.cutting）：
  POST /rolls                          登记布卷（指定已完成会话 + 矩形格图）
  GET  /rolls                          布卷列表
  GET  /rolls/{id}                     布卷详情（格图/颜色快照/疵区）
  POST /rolls/{id}/defects             报矩形疵区（撤销占用/隔离裁出）
  POST /orders                         建订单（按顺序列样片颜色图与留边）
  GET  /orders                         订单列表
  GET  /orders/{id}                    订单查询（每份状态、未结案裁切单、隔离记录）
  POST /orders/{id}/arrange           补排：最多份数 + 字典序落点
  POST /tickets                        凭占用领裁切单（可带客户端编号幂等）
  GET  /tickets/{id}                   裁切单查询
  POST /tickets/{id}/report            报告 cut / uncut（同编号同结果重送幂等）
  GET  /quarantine                     已隔离裁出记录查询

协作改稿与试织发布路由（loom.drafts）：
  POST /patterns                       用既有行/[区域,颜色]格式创建图样初稿
  GET  /patterns                       图样列表
  GET  /patterns/{id}                  图样详情（当前版本 + 版本/试织/发布摘要）
  GET  /patterns/{id}/versions/{v}     查询指定版本草稿（不传版本=当前）
  POST /patterns/{id}/revisions        交回一批修改（带 base_version，整批合并/冲突拒绝）
  POST /patterns/{id}/trials           对指定版本+夹具+拍数上限模拟试织（成功/阻塞留档）
  GET  /patterns/{id}/trials           该图样的试织记录
  GET  /trials/{tid}                   试织记录详情
  POST /patterns/{id}/publications     用仍为当前版本的成功试织发布（冻结参数）
  GET  /patterns/{id}/publications     该图样的发布记录
  GET  /publications                   全部发布记录
  GET  /publications/{pid}             发布详情（冻结图样/夹具/拍数上限）

  POST /sessions 除原有直接提交 fixture+pattern 外，还支持
  {"publish_id": "PUB-..."} 凭发布编号开机，使用试织时冻结的参数。
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Tuple
from urllib.parse import urlparse

from .brute import brute_force, crosscheck_random
from .cutting import CutError, CuttingService
from .drafts import DraftError, DraftService
from .model import LoomError, parse_fixture, parse_pattern
from .session import InfeasibleError, Session
from .solver import solve

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DATA_DIR = os.path.join(REPO_ROOT, "data")


class ServerState:
    def __init__(self, data_dir: str | None = None) -> None:
        self.lock = threading.RLock()
        self.sessions: Dict[str, Session] = {}
        # data_dir=None 时裁样/改稿状态只在内存（测试用）；给目录则原子落盘，
        # 重启后从 cutting_state.json / draft_state.json 恢复全部已受理业务。
        self.cutting = CuttingService(data_dir=data_dir)
        self.drafts = DraftService(data_dir=data_dir)


STATE = ServerState()


def _json_error(status: int, message: str, extra: dict | None = None
                ) -> Tuple[int, dict]:
    body = {"error": message}
    if extra:
        body.update(extra)
    return status, body


class Handler(BaseHTTPRequestHandler):
    server_version = "WeavingLoom/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # 安静
        return

    # ------------------------------------------------------------ 基础收发

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LoomError(f"请求体不是合法 JSON: {exc}")
        if not isinstance(data, dict):
            raise LoomError("请求体必须是 JSON 对象")
        return data

    def _send(self, status: int, body: Any) -> None:
        payload = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    # ------------------------------------------------------------ 路由

    def _route(self, method: str) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        state: ServerState = getattr(self.server, "state", STATE)
        try:
            data = self._read_json() if method == "POST" else {}
            with state.lock:
                status, body = self._dispatch(method, path, data, state)
        except InfeasibleError as exc:
            status, body = 422, {"error": str(exc), "blocker": exc.blocker}
        except CutError as exc:
            status, body = exc.status, {"error": str(exc)}
        except DraftError as exc:
            body: Dict[str, Any] = {"error": str(exc)}
            if exc.conflicts:
                body["conflicts"] = exc.conflicts
            status = exc.status
        except LoomError as exc:
            status, body = 400, {"error": str(exc)}
        except (TypeError, ValueError) as exc:
            status, body = 400, {"error": f"参数错误: {exc}"}
        except Exception as exc:  # noqa: BLE001
            status, body = 500, {"error": f"内部错误: {exc}"}
        self._send(status, body)

    def _get_session(self, state: ServerState, sid: str) -> Session:
        sess = state.sessions.get(sid)
        if sess is None:
            raise LoomError(f"会话不存在: {sid}")
        return sess

    def _dispatch(self, method: str, path: str, data: dict,
                  state: ServerState) -> Tuple[int, Any]:
        cut = state.cutting

        if method == "GET" and path == "/health":
            return 200, {"status": "ok",
                         "sessions": len(state.sessions),
                         "rolls": len(cut.rolls),
                         "orders": len(cut.orders),
                         "tickets": len(cut.tickets),
                         "patterns": len(state.drafts.drafts),
                         "trials": len(state.drafts.trials),
                         "publications": len(state.drafts.publications),
                         "persistence": cut.data_dir or "memory"}

        # -------------------------------------------------------- 裁样：布卷
        if method == "POST" and path == "/rolls":
            sid = str(data.get("session_id") or "")
            if not sid:
                raise CutError("登记布卷必须指定 session_id")
            sess = state.sessions.get(sid)
            if sess is None:
                raise CutError(f"织机会话不存在: {sid}", status=404)
            roll = cut.register_roll(
                sess, data.get("grid"), roll_id=data.get("id"))
            return 201, cut.roll_view(roll)

        if method == "GET" and path == "/rolls":
            return 200, {"rolls": cut.list_rolls()}

        parts = [p for p in path.split("/") if p]

        if len(parts) == 2 and parts[0] == "rolls":
            rid = parts[1]
            if method == "GET":
                return 200, cut.roll_detail(rid)
            return _json_error(405, f"{path} 只支持 GET")

        if len(parts) == 3 and parts[0] == "rolls" and parts[2] == "defects":
            rid = parts[1]
            if method != "POST":
                return _json_error(405, f"{path} 只支持 POST")
            return 201, cut.add_defect(rid, data)

        # -------------------------------------------------------- 裁样：订单
        if method == "POST" and path == "/orders":
            order = cut.create_order(data.get("items"),
                                     order_id=data.get("id"))
            return 201, cut.order_view(order)

        if method == "GET" and path == "/orders":
            return 200, {"orders": cut.list_orders()}

        if len(parts) == 2 and parts[0] == "orders":
            oid = parts[1]
            if method == "GET":
                return 200, cut.order_detail(oid)
            return _json_error(405, f"{path} 只支持 GET")

        if (len(parts) == 3 and parts[0] == "orders"
                and parts[2] == "arrange"):
            oid = parts[1]
            if method != "POST":
                return _json_error(405, f"{path} 只支持 POST")
            return 200, cut.arrange(oid)

        # -------------------------------------------------------- 裁样：裁切单
        if method == "POST" and path == "/tickets":
            occ_id = data.get("occupancy_id")
            if not occ_id:
                raise CutError("领单必须指定 occupancy_id（补排返回的具体占用）")
            ticket, replayed = cut.claim(
                str(occ_id), ticket_id=data.get("ticket_id"))
            return (200 if replayed else 201), cut.ticket_view(ticket)

        if len(parts) == 2 and parts[0] == "tickets":
            tid = parts[1]
            if method == "GET":
                return 200, cut.ticket_detail(tid)
            return _json_error(405, f"{path} 只支持 GET")

        if (len(parts) == 3 and parts[0] == "tickets"
                and parts[2] == "report"):
            tid = parts[1]
            if method != "POST":
                return _json_error(405, f"{path} 只支持 POST")
            return 200, cut.report(tid, str(data.get("result") or ""))

        if method == "GET" and path == "/quarantine":
            return 200, {"quarantined_cuts": cut.quarantined()}

        # -------------------------------------------------- 协作改稿：图样
        drf = state.drafts

        if method == "POST" and path == "/patterns":
            view = drf.create_draft(data.get("pattern"),
                                    draft_id=data.get("id"))
            return 201, view

        if method == "GET" and path == "/patterns":
            return 200, {"patterns": drf.list_drafts()}

        if method == "GET" and path == "/publications":
            return 200, {"publications": drf.list_publications()}

        if method == "GET" and path == "/trials":
            return 200, {"trials": [drf.trial_view(t)
                                    for t in sorted(drf.trials.values(),
                                                    key=lambda t: t.created_at)]}

        # /patterns/{id} 与 /patterns/{id}/{sub}[/{v}]
        if len(parts) >= 2 and parts[0] == "patterns":
            pid = parts[1]
            if len(parts) == 2:
                if method == "GET":
                    return 200, drf.draft_detail(pid)
                return _json_error(405, f"{path} 只支持 GET")
            sub = parts[2]
            if sub == "revisions" and len(parts) == 3:
                if method != "POST":
                    return _json_error(405, f"{path} 只支持 POST")
                return 201, drf.submit_revision(
                    pid, data.get("base_version"), data.get("operations"))
            if sub == "versions" and len(parts) == 4:
                if method != "GET":
                    return _json_error(405, f"{path} 只支持 GET")
                try:
                    version = int(parts[3])
                except ValueError:
                    raise LoomError(f"版本号必须是整数: {parts[3]!r}")
                return 200, drf.version_detail(pid, version)
            if sub == "trials" and len(parts) == 3:
                if method == "POST":
                    return 201, drf.record_trial(pid, data)
                if method == "GET":
                    d = drf.get_draft(pid)
                    return 200, {"draft_id": pid,
                                 "trials": [drf.trial_view(t)
                                            for t in sorted(d.trials.values(),
                                                             key=lambda x: x.created_at)]}
                return _json_error(405, f"{path} 只支持 GET/POST")
            if sub == "publications" and len(parts) == 3:
                if method == "POST":
                    return 201, drf.publish(pid, data)
                if method == "GET":
                    d = drf.get_draft(pid)
                    return 200, {"draft_id": pid,
                                 "publications": [drf.publication_view(p)
                                                  for p in sorted(
                                                      d.publications.values(),
                                                      key=lambda x: x.created_at)]}
                return _json_error(405, f"{path} 只支持 GET/POST")

        if len(parts) == 2 and parts[0] == "trials":
            if method == "GET":
                return 200, drf.trial_detail(parts[1])
            return _json_error(405, f"{path} 只支持 GET")

        if len(parts) == 2 and parts[0] == "publications":
            if method == "GET":
                return 200, drf.publication_detail(parts[1])
            return _json_error(405, f"{path} 只支持 GET")

        # -------------------------------------------------------- 织机既有路由
        if method == "POST" and path == "/sessions":
            sid = str(data.get("id") or uuid.uuid4().hex[:12])
            if sid in state.sessions:
                return _json_error(409, f"会话 ID 已存在: {sid}")
            publish_id = data.get("publish_id")
            if publish_id is not None:
                # 发布编号开机：使用试织时冻结的图样/夹具/拍数上限，
                # 不随后来的草稿版本或发布改动。
                if "fixture" in data or "pattern" in data:
                    raise LoomError(
                        "凭发布编号开机（publish_id）与直接提交 fixture/pattern "
                        "开会话是两种互斥用法，不要同时提供")
                pub = drf.get_publication(str(publish_id))
                # 发布只可能来自成功试织；同参数重解必然可行，若仍无解会由
                # 路由层统一映射为 422 + blocker。
                sess = Session(sid, pub.fixture, pub.pattern,
                               horizon=pub.horizon)
                state.sessions[sid] = sess
                plan = sess.current_plan()
                return 201, {"session_id": sid,
                             "status": sess.status,
                             "initial_plan": plan.to_json(),
                             "publish_id": pub.publish_id,
                             "pattern_draft_id": pub.draft_id,
                             "pattern_version": pub.version}
            horizon = data.get("horizon")
            try:
                sess = Session(sid, data["fixture"], data["pattern"],
                               horizon=int(horizon) if horizon is not None
                               else None)
            except KeyError as exc:
                raise LoomError(f"缺少字段 {exc}")
            state.sessions[sid] = sess
            plan = sess.current_plan()
            return 201, {"session_id": sid,
                         "status": sess.status,
                         "initial_plan": plan.to_json()}

        if method == "POST" and path == "/solve":
            try:
                fixture = parse_fixture(data["fixture"])
                pattern = parse_pattern(data["pattern"])
            except KeyError as exc:
                raise LoomError(f"缺少字段 {exc}")
            result = solve(fixture, pattern,
                           horizon=int(data["horizon"])
                           if data.get("horizon") is not None else None)
            return (200 if result.feasible else 422), result.to_json()

        if method == "POST" and path == "/crosscheck":
            iters = int(data.get("iterations", 200))
            seed = int(data.get("seed", 20261201))
            if "fixture" in data and "pattern" in data:
                fixture = parse_fixture(data["fixture"])
                pattern = parse_pattern(data["pattern"])
                ok, detail = brute_force(
                    fixture, pattern,
                    horizon=int(data["horizon"])
                    if data.get("horizon") is not None else None)
                return (200 if ok else 409), {"passed": ok, "detail": detail}
            return 200, crosscheck_random(iterations=iters, seed=seed)

        if len(parts) == 3 and parts[0] == "sessions":
            sid, sub = parts[1], parts[2]
            sess = self._get_session(state, sid)
            routes: Dict[str, Tuple[str, Callable[[], Any]]] = {
                "progress": ("GET", lambda: sess.progress()),
                "recovery": ("GET", lambda: sess.recovery()),
                "dispatch": ("POST", lambda: sess.dispatch()),
                "resume": ("POST", lambda: sess.resume()),
                "cancel": ("POST", lambda: sess.cancel_plan()),
            }
            if sub in routes:
                want_method, fn = routes[sub]
                if method != want_method:
                    return _json_error(405, f"{path} 只支持 {want_method}")
                return 200, fn()
            post_routes = {
                "receipts": lambda: sess.accept_receipt(data),
                "pause": lambda: sess.pause(data),
                "swap": lambda: sess.swap_shuttle(data),
                "replan": lambda: sess.replan(data),
            }
            if sub in post_routes:
                if method != "POST":
                    return _json_error(405, f"{path} 只支持 POST")
                return 200, post_routes[sub]()
        return _json_error(404, f"没有路由 {method} {path}")


class WorkshopHTTPServer(ThreadingHTTPServer):
    """线程化本地服务；放大监听 backlog 以承受裁床并发抢单突发。

    标准库默认 ``request_queue_size=5``，在 20+ 线程同时领单的连接突发下
    会撑满已完成握手队列，内核可能直接 RST 个别连接（客户端表现为
    ConnectionResetError）。本地工坊场景把 backlog 提到 256。
    """

    request_queue_size = 256
    daemon_threads = True


def make_server(host: str = "127.0.0.1", port: int = 8080,
                data_dir: str | None = None) -> ThreadingHTTPServer:
    httpd = WorkshopHTTPServer((host, port), Handler)
    httpd.state = ServerState(data_dir=data_dir)  # type: ignore[attr-defined]
    return httpd


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="织造工坊实训机：排梭与裁样后端")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--data-dir", default=os.environ.get("WEAVING_CUT_DATA",
                                                        DEFAULT_DATA_DIR),
                   help="业务持久化目录（裁样 cutting_state.json 与协作改稿 "
                        "draft_state.json，重启恢复）；也可用环境变量 "
                        "WEAVING_CUT_DATA")
    args = ap.parse_args()
    httpd = make_server(args.host, args.port, data_dir=args.data_dir)
    print(f"织造工坊后端运行于 http://{args.host}:{args.port} "
          f"（裁样数据目录: {args.data_dir}）")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.shutdown()


if __name__ == "__main__":
    main()
