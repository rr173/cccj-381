"""本地 HTTP 适配器（不接硬件）。

路由：
  POST /sessions                       创建会话并下达初始计划
  GET  /sessions/{id}/progress         实作进度
  GET  /sessions/{id}/recovery         恢复方案查询
  POST /sessions/{id}/dispatch         计划下一拍下达（计划下达不算已织）
  POST /sessions/{id}/receipts         逐拍实际回执
  POST /sessions/{id}/pause            暂停（带至末拍的完整累计实况）
  POST /sessions/{id}/swap             暂停态换梭
  POST /sessions/{id}/replan           恢复规划（可重用未发出动作）
  POST /sessions/{id}/resume           恢复运行
  POST /sessions/{id}/cancel           取消当前计划
  POST /crosscheck                     小织机穷举对照
  POST /solve                          只做一次性排梭求解
  GET  /health                         健康检查
"""
from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Tuple
from urllib.parse import urlparse

from .brute import brute_force, crosscheck_random
from .model import LoomError, parse_fixture, parse_pattern
from .session import InfeasibleError, Session
from .solver import solve


class ServerState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.sessions: Dict[str, Session] = {}


STATE = ServerState()


def _json_error(status: int, message: str, extra: dict | None = None
                ) -> Tuple[int, dict]:
    body = {"error": message}
    if extra:
        body.update(extra)
    return status, body


class Handler(BaseHTTPRequestHandler):
    server_version = "WeavingLoom/1.0"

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
        try:
            data = self._read_json() if method == "POST" else {}
            with STATE.lock:
                status, body = self._dispatch(method, path, data)
        except InfeasibleError as exc:
            status, body = 422, {"error": str(exc), "blocker": exc.blocker}
        except LoomError as exc:
            status, body = 400, {"error": str(exc)}
        except (TypeError, ValueError) as exc:
            status, body = 400, {"error": f"参数错误: {exc}"}
        except Exception as exc:  # noqa: BLE001
            status, body = 500, {"error": f"内部错误: {exc}"}
        self._send(status, body)

    def _get_session(self, sid: str) -> Session:
        sess = STATE.sessions.get(sid)
        if sess is None:
            raise LoomError(f"会话不存在: {sid}")
        return sess

    def _dispatch(self, method: str, path: str, data: dict
                  ) -> Tuple[int, Any]:
        if method == "GET" and path == "/health":
            return 200, {"status": "ok",
                         "sessions": len(STATE.sessions)}

        if method == "POST" and path == "/sessions":
            sid = str(data.get("id") or uuid.uuid4().hex[:12])
            if sid in STATE.sessions:
                return _json_error(409, f"会话 ID 已存在: {sid}")
            horizon = data.get("horizon")
            try:
                sess = Session(sid, data["fixture"], data["pattern"],
                               horizon=int(horizon) if horizon is not None
                               else None)
            except KeyError as exc:
                raise LoomError(f"缺少字段 {exc}")
            STATE.sessions[sid] = sess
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

        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[0] == "sessions":
            sid, sub = parts[1], parts[2]
            sess = self._get_session(sid)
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


def make_server(host: str = "127.0.0.1", port: int = 8080
                ) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), Handler)


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="织造工坊实训机排梭后端")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()
    httpd = make_server(args.host, args.port)
    print(f"织造排梭后端运行于 http://{args.host}:{args.port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.shutdown()


if __name__ == "__main__":
    main()
